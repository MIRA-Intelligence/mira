"""Stage-scoped subagent assignments and host-validated JSON deliveries."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from mira_engine.agent.tools.base import Tool
from mira_engine.utils.locks import atomic_write_text


def _relative_path(value: str) -> Path:
    if not isinstance(value, str) or not value.strip() or value.startswith("~"):
        raise ValueError(f"Expected a relative file path, got {value!r}")
    path = Path(value)
    if (
        not path.name
        or path.anchor  # On Windows, "/file" is rooted but not absolute without a drive.
        or ".." in path.parts
        or any(c in value for c in ("\\", ":", "\0"))
    ):
        raise ValueError(f"Unsafe relative path: {value!r}")
    return path


def contained_path(root: Path, value: str) -> Path:
    """Check even previously resolved roots again in case a symlink has changed."""
    path = (root / _relative_path(value)).resolve()
    if root.resolve() != root or not path.is_relative_to(root) or path == root:
        raise ValueError(f"Path {value!r} must stay inside {root}")
    return path


def _check_refs(node: Any) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and isinstance(value, str):
                if not value.startswith("#"):
                    raise ValueError(f"External schema reference is not allowed: {value!r}")
            _check_refs(value)
    elif isinstance(node, list):
        for item in node:
            _check_refs(item)


@dataclass(frozen=True)
class Manifest:
    """A project-local list of task identities supplied by an earlier stage."""

    path: str
    key: str
    bind: tuple[str, ...]

    @classmethod
    def parse(cls, raw: Any) -> Manifest:
        if not isinstance(raw, dict) or set(raw) - {"manifest", "key", "bind"}:
            raise ValueError("for_each requires manifest, key and optional bind")
        path = _relative_path(raw.get("manifest"))
        key, bind = raw.get("key"), raw.get("bind", [])
        if not isinstance(bind, list) or not all(isinstance(k, str) and k for k in [key, *bind]):
            raise ValueError("for_each needs a key and a list of binding names")
        if len(set([key, *bind])) != 1 + len(bind):
            raise ValueError("Duplicate for_each binding")
        return cls(path.as_posix(), key, tuple(bind))


@dataclass(frozen=True)
class AssignmentSpec:
    role: str
    destination: str
    schema: dict[str, Any]
    max_iterations: int | None = None
    reserve_finalization: int = 1
    max_retries: int = 2
    for_each: Manifest | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role.strip():
            raise ValueError("Assignment requires a nonempty role")
        _relative_path(self.destination)
        if self.max_iterations is not None and (
            type(self.max_iterations) is not int or self.max_iterations < 1
        ):
            raise ValueError("max_iterations must be a positive integer")
        if type(self.reserve_finalization) is not int or self.reserve_finalization < 0:
            raise ValueError("reserve_finalization must be a nonnegative integer")
        if self.max_iterations is not None and self.reserve_finalization > self.max_iterations:
            raise ValueError("reserve_finalization cannot exceed max_iterations")
        if type(self.max_retries) is not int or self.max_retries < 0:
            raise ValueError("max_retries must be a nonnegative integer")
        if not isinstance(self.schema, dict):
            raise ValueError("Assignment output.schema must be a schema object or local JSON file")
        try:
            if json.loads(json.dumps(self.schema, allow_nan=False)) != self.schema:
                raise ValueError("Schema must be a JSON object with string keys")
            _check_refs(self.schema)
            Draft202012Validator.check_schema(self.schema)
            types = self.schema.get("type", "object")
            if "object" not in (types if isinstance(types, list) else [types]):
                raise ValueError("Assignment output.schema must allow an object result")
            if self.for_each:
                if "{item}" not in self.destination or ":" in self.role:
                    raise ValueError("for_each needs a simple role and a destination containing {item}")
                for key in (self.for_each.key, *self.for_each.bind):
                    field = self.schema.get("properties", {}).get(key)
                    if not isinstance(field, dict) or field.get("type") != "string" or "const" in field:
                        raise ValueError(f"for_each requires a string schema property for {key}")
            elif "{item}" in self.destination:
                raise ValueError("A destination containing {item} requires for_each")
        except (SchemaError, TypeError, RecursionError) as exc:
            raise ValueError(f"Invalid assignment output.schema: {exc}") from exc

    @classmethod
    def parse(cls, raw: dict[str, Any], workflow_root: Path) -> AssignmentSpec:
        if not isinstance(raw, dict) or not isinstance(raw.get("output"), dict):
            raise ValueError("Each assignment requires an output object")
        budget = raw.get("budget", {})
        if not isinstance(budget, dict):
            raise ValueError("Assignment budget must be an object")
        output = raw["output"]
        schema = output.get("schema")
        if isinstance(schema, str):
            path = contained_path(workflow_root, schema)
            if not path.is_file():
                raise ValueError(f"Missing assignment schema: {schema}")
            schema = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            role=raw.get("role"),
            destination=output.get("destination"),
            schema=schema,
            max_iterations=budget.get("max_iterations"),
            reserve_finalization=budget.get("reserve_finalization", 1),
            max_retries=output.get("max_retries", 2),
            for_each=Manifest.parse(raw["for_each"]) if "for_each" in raw else None,
        )

    def expand(self, data: bytes) -> Iterator[AssignmentSpec]:
        """Bind both the filename and result fields; the worker chooses neither."""
        source = self.for_each
        if source is None:
            yield self
            return
        rows = json.loads(data)
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"Expected a nonempty task list in {source.path}")
        fields = (source.key, *source.bind)
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(key), str) and row[key].strip() for key in fields
            ):
                raise ValueError(f"Missing task identity in {source.path}: {fields}")
            item = row[source.key]
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}", item) or item.casefold() in seen:
                raise ValueError(f"Unsafe or duplicate task key in {source.path}")
            seen.add(item.casefold())
            schema = deepcopy(self.schema)
            schema["required"] = list(dict.fromkeys([*schema.get("required", []), *fields]))
            for key in fields:
                schema["properties"][key]["const"] = row[key]
            yield replace(
                self, role=f"{self.role}:{item}", destination=self.destination.replace("{item}", item),
                schema=schema, for_each=None,
            )

    def validate_result(self, result: Any) -> str:
        """Validate the exact JSON value being written, without parameter coercion."""
        if not isinstance(result, dict):
            raise ValueError("result must be a JSON object, not a string")
        text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if json.loads(text) != result:
            raise ValueError("result must contain only JSON values and string keys")
        # An explicit empty registry disables jsonschema's default remote retrieval.
        try:
            Draft202012Validator(self.schema, registry=Registry()).validate(result)
        except ValidationError as exc:
            raise ValueError(f"result{exc.json_path[1:]}: {exc.message}") from exc
        except Unresolvable as exc:
            raise ValueError(f"Unresolved schema reference: {exc}") from exc
        return text

    def verifies(self, root: Path, receipt: Any, *, check_schema: bool = True) -> bool:
        if not isinstance(receipt, dict) or receipt.get("path") != self.destination:
            return False
        try:
            path = contained_path(root, self.destination)
            if not path.is_file():
                return False
            with path.open("rb") as fh:
                if hashlib.file_digest(fh, "sha256").hexdigest() != receipt.get("sha256"):
                    return False
                # Check the schema when admitting a receipt, including on resume. Later
                # stage checks need only verify that the admitted bytes haven't changed.
                if check_schema:
                    fh.seek(0)
                    self.validate_result(json.load(fh))
                return True
        except (OSError, RuntimeError, TypeError, ValueError):
            return False


# A string is an ordinary named job, a spec is a verified job. An empty map
# keeps legacy spawn semantics; None means the stage's manifest is unavailable.
Assignment = tuple[AssignmentSpec | str, Path]
Assignments = dict[str, Assignment]
_provider: ContextVar[Callable[[], Assignments | None] | None] = ContextVar(
    "workflow_assignment_provider", default=None
)


@contextmanager
def assignment_scope(provider: Callable[[], Assignments | None] | None) -> Iterator[None]:
    token = _provider.set(provider)
    try:
        yield
    finally:
        _provider.reset(token)


def current_assignments() -> Assignments | None:
    provider = _provider.get()
    return provider() if provider is not None else {}


class SubmitResultTool(Tool):
    """One successful, host-written delivery per assigned subagent."""

    name = "submit_result"

    def __init__(self, spec: AssignmentSpec, *, root: Path) -> None:
        self.spec = spec
        self._root = root
        self.submitted = False
        self.receipt: dict[str, Any] = {}
        self.attempts = 0

    @property
    def description(self) -> str:
        return (
            f"Submit the final {self.spec.role} result as a JSON object. "
            f"The host validates it and writes {self.spec.destination}."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        # Keep fragment refs relative to the nested result schema, not the envelope.
        schema = {"$id": "urn:mira:result", **deepcopy(self.spec.schema), "type": "object"}
        return {
            "type": "object",
            "properties": {"result": schema},
            "required": ["result"],
            "additionalProperties": False,
        }

    def cast_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return params

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        # The registry rejects malformed envelopes before execute() can observe them.
        if (
            not isinstance(params, dict)
            or set(params) != {"result"}
            or not isinstance(params["result"], dict)
        ):
            self.attempts += 1
            return ["Expected exactly one required 'result' JSON object (not a JSON string)"]
        return []

    async def execute(self, **kwargs: Any) -> str:
        if errors := self.validate_params(kwargs):
            return f"Error: {errors[0]}"
        if self.submitted:
            self.attempts += 1
            return "Error: A result was already submitted."
        try:
            text = self.spec.validate_result(kwargs["result"])
            data = text.encode("utf-8")
            path = contained_path(self._root, self.spec.destination)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, text)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            self.attempts += 1
            return f"Error: submit_result rejected: {str(exc)[:1000]}"
        self.receipt = {
            "path": self.spec.destination,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }
        self.submitted = True
        return json.dumps(self.receipt, ensure_ascii=False)
