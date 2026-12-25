"""Send log (发送记录): what Mira sent off the machine, and to whom.

One record per request a provider actually sends (a retry or a fallback is a
new request and a new record), plus one per outbound-gate decision on a tool
call. A private session's LLM records keep the payload as sent, so the user
can read exactly what left; a normal session's keep only its size and hash.

The records live in ``MIRA_HOME/private/send-log`` (one file per day, readable
by the user only), which no agent can read or write and no sandbox mounts.
Files older than the retention are deleted.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import threading
import uuid
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from loguru import logger

DEFAULT_RETENTION_DAYS = 30
# Request fields that are content or say how it is used. Credentials, headers
# and transport options are never copied.
_BODY_FIELDS = (
    "model", "system", "instructions", "messages", "input", "tool_choice",
    "max_tokens", "max_output_tokens", "max_completion_tokens", "temperature",
    "reasoning", "reasoning_effort",
)
_EXPORT_COLUMNS = (
    "id", "time", "kind", "session", "chat_id", "channel", "project", "sensitivity",
    "provider", "model", "endpoint", "tool", "target", "decision", "reason",
    "messages", "characters", "images", "tools", "sha256", "payload",
)

_retention_days = DEFAULT_RETENTION_DAYS
_lock = threading.Lock()
_pruned_on: date | None = None


def configure(retention_days: int | None) -> None:
    global _retention_days, _pruned_on
    _retention_days = max(1, int(retention_days or DEFAULT_RETENTION_DAYS))
    _pruned_on = None


def log_dir() -> Path:
    from mira_engine.config.paths import get_home_dir

    return get_home_dir().expanduser() / "private" / "send-log"


# ── what a request carries ───────────────────────────────────────────


def _image_note(data: str) -> str:
    try:
        size = len(base64.b64decode(data.split(",", 1)[-1], validate=False))
    except (ValueError, TypeError):
        size = len(data)
    return f"[image, {size} bytes, sha256 {hashlib.sha256(data.encode()).hexdigest()[:16]}]"


def _strip_images(value: Any, counter: list[int]) -> Any:
    """The same structure, with inline image bytes replaced by a note of their size and hash."""
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value[:100]:
            counter[0] += 1
            return _image_note(value)
        return value
    if isinstance(value, list):
        return [_strip_images(item, counter) for item in value]
    if isinstance(value, dict):
        if value.get("type") == "base64" and isinstance(value.get("data"), str):  # Anthropic image source
            counter[0] += 1
            return {**value, "data": _image_note(value["data"])}
        return {key: _strip_images(item, counter) for key, item in value.items()}
    return value


def _tool_names(tools: Any) -> list[str]:
    names = []
    for tool in tools if isinstance(tools, list) else []:
        if isinstance(tool, dict):
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            if name := fn.get("name"):
                names.append(str(name))
    return names


def _characters(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_characters(item) for item in value)
    if isinstance(value, dict):
        return sum(_characters(item) for item in value.values())
    return 0


def describe_body(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(payload, stats)``: the content a request body sends, and its size."""
    images = [0]
    payload = {key: _strip_images(body[key], images) for key in _BODY_FIELDS if key in body}
    # Compatible SDKs merge extra_body into the wire JSON. Only expose effort,
    # never arbitrary gateway extensions or credentials from this dictionary.
    output = body.get("output_config")
    if isinstance(output, dict) and isinstance(output.get("effort"), str):
        payload["output_config"] = {"effort": output["effort"]}
    extra = body.get("extra_body")
    if isinstance(extra, dict):
        if isinstance(extra.get("reasoning_effort"), str):
            payload["reasoning_effort"] = extra["reasoning_effort"]
        reasoning = extra.get("reasoning")
        if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
            payload["reasoning"] = {"effort": reasoning["effort"]}
    tools = _tool_names(body.get("tools"))
    if tools:
        payload["tools"] = tools  # the schemas are Mira's own, not the user's data
    conversation = payload.get("messages", payload.get("input"))
    stats = {
        "messages": len(conversation) if isinstance(conversation, list) else 0,
        "characters": _characters({k: v for k, v in payload.items() if k != "tools"}),
        "images": images[0],
        "tools": len(tools),
    }
    return payload, stats


# ── writing ──────────────────────────────────────────────────────────


def _turn_fields() -> dict[str, Any]:
    from mira_engine.security.outbound import get_turn

    turn = get_turn()
    if turn is None:
        return {"session": "", "chat_id": "", "channel": "", "project": "", "sensitivity": "normal"}
    project = ""
    if turn.session_key.startswith("project:"):
        project = turn.session_key.split(":", 2)[1]
    return {
        "session": turn.session_key,
        "chat_id": turn.chat_id,
        "channel": turn.channel,
        "project": project,
        "sensitivity": turn.sensitivity,
    }


def _endpoint(url: str | None) -> str:
    if not url:
        return ""
    parsed = urlparse(url if "://" in url else f"https://{url}")
    return parsed.hostname or ""


def llm_request(provider: str, model: str | None, endpoint: str | None, body: dict[str, Any]) -> None:
    """Record one request to a model provider, just before it is sent."""
    try:
        fields = _turn_fields()
        payload, stats = describe_body(body)
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()
        ).hexdigest()
        record = {
            "kind": "llm",
            **fields,
            "provider": provider,
            "model": str(model or body.get("model") or ""),
            "endpoint": _endpoint(endpoint),
            **stats,
            "sha256": digest,
        }
        if fields["sensitivity"] == "sensitive":
            record["payload"] = payload
        append(record)
    except Exception as exc:  # noqa: BLE001 - logging must never stop a request
        logger.warning("Cannot record the request to {}: {}", provider, exc)


def append(record: dict[str, Any]) -> None:
    now = datetime.now().astimezone()
    record = {"id": uuid.uuid4().hex, "time": now.isoformat(timespec="seconds"), **record}
    line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
    directory = log_dir()
    try:
        with _lock:
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, 0o700)
            _prune(now.date(), directory)
            fd = os.open(directory / f"{now.date().isoformat()}.jsonl",
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError as exc:
        logger.warning("Cannot write the send log: {}", exc)


def _prune(today: date, directory: Path) -> None:
    global _pruned_on
    if _pruned_on == today:
        return
    _pruned_on = today
    oldest = today - timedelta(days=_retention_days - 1)
    for day, path in _day_files(directory):
        if day < oldest:
            path.unlink(missing_ok=True)


# ── reading ──────────────────────────────────────────────────────────


def _day_files(directory: Path) -> list[tuple[date, Path]]:
    files = []
    for path in directory.glob("*.jsonl") if directory.is_dir() else []:
        try:
            files.append((date.fromisoformat(path.stem), path))
        except ValueError:
            continue
    return sorted(files)


def records(
    *,
    since: date | None = None,
    until: date | None = None,
    chat_id: str | None = None,
    project: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Records oldest first, filtered by day, conversation and project."""
    for day, path in _day_files(log_dir()):
        if (since and day < since) or (until and day > until):
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if chat_id is not None and record.get("chat_id") != chat_id:
                        continue
                    if project is not None and record.get("project") != project:
                        continue
                    yield record
        except OSError as exc:
            logger.warning("Cannot read {}: {}", path, exc)


def session_page(chat_id: str, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """Newest first, without payloads (``has_payload`` says one can be fetched)."""
    found = list(records(chat_id=chat_id))
    found.reverse()
    page = []
    for record in found[offset:offset + limit]:
        payload = record.pop("payload", None)
        page.append({**record, "has_payload": payload is not None})
    more = offset + limit < len(found)
    return {"records": page, "total": len(found), "next_offset": offset + limit if more else None}


def find(chat_id: str, record_id: str) -> dict[str, Any] | None:
    for record in records(chat_id=chat_id):
        if record.get("id") == record_id:
            return record
    return None


def export_csv(rows: Iterator[dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        if "payload" in row:
            row = {**row, "payload": json.dumps(row["payload"], ensure_ascii=False)}
        writer.writerow(row)
    return out.getvalue()


def export_jsonl(rows: Iterator[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
