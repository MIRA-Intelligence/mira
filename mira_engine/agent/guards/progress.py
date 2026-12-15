"""Bounded, run-local measurements. Activity is not evidence of delivery."""

from collections import Counter, deque
from dataclasses import dataclass, field
from hashlib import sha256
from json import dumps
from typing import Any


def fingerprint(value: Any) -> bytes:
    """Keep neither tool arguments nor results. Include the tail of long outputs."""
    if isinstance(value, str):
        return sha256(b"s" + value.encode("utf-8", "surrogatepass")).digest()
    try:
        data = dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        data = repr(value)
    return sha256(b"j" + data.encode("utf-8", "surrogatepass")).digest()


@dataclass
class ProgressTracker:
    """Heuristics are shadow-only: emit a signal, never decide that work failed."""

    calls: int = 0
    blocked: int = 0
    errors: int = 0
    tokens: int = 0
    deliveries: int = 0
    artifact_writes: int = 0
    evidence_changes: int = 0
    stage_changes: int = 0
    stage: str | None = None
    signals: Counter[str] = field(default_factory=Counter)
    _recent: deque[tuple[bytes, bytes]] = field(default_factory=lambda: deque(maxlen=12))
    _failures: deque[bytes] = field(default_factory=lambda: deque(maxlen=3))
    _exploration: int = 0

    def usage(self, usage: dict[str, Any]) -> None:
        # Diagnostics must not make a provider's optional usage fields fatal.
        def count(key: str) -> int:
            value = usage.get(key)
            return value if type(value) is int and value >= 0 else 0

        self.tokens += count("total_tokens") or count("prompt_tokens") + count("completion_tokens")

    def transition(self, stage: str | None) -> None:
        if self.stage != stage:
            if self.stage is not None:
                self.stage_changes += 1
            self.stage = stage
            self._recent.clear()
            self._failures.clear()
            self._exploration = 0

    def observe(self, name: str, key: bytes, output: bytes, status: str) -> str | None:
        self.calls += 1
        if status == "blocked":
            self.blocked += 1
            return None
        if status == "error":
            self.errors += 1
            self._failures.append(output)
            if len(self._failures) == 3 and len(set(self._failures)) == 1:
                self._failures.clear()
                return "repeated_failure"
            return None
        self._failures.clear()
        if name == "submit_result":
            self.deliveries += 1
        if name in {"write_file", "edit_file", "publish_workflow_artifact", "submit_result"}:
            self.artifact_writes += 1
        if name not in {"list_dir", "read_file", "glob", "grep", "web_search", "web_fetch", "exec"}:
            self._exploration = 0
            self._recent.clear()
            return None
        if not any(previous == output for _, previous in self._recent):
            self.evidence_changes += 1
        self._recent.append((key, output))
        recent = list(self._recent)
        for width in (2, 3, 4):
            if (
                len(recent) >= 3 * width
                and len(set(recent[-width:])) > 1
                and recent[-3 * width :] == recent[-width:] * 3
            ):
                self._recent.clear()
                return "pattern_loop"
        # exec can also be a build or a test. Do not infer a lack of output from it.
        self._exploration = 0 if name == "exec" else self._exploration + 1
        if self._exploration and self._exploration % 12 == 0:
            if len({digest for _, digest in self._recent}) <= 3:
                return "low_information_gain"
            return "extended_exploration"
        return None
