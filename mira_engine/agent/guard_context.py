"""Execution-local read observations and copy-on-write provider context."""

from __future__ import annotations

from pathlib import Path

from mira_engine.agent.tools.filesystem import ReadFileSpan, ReadFileText

_MAX_READS = 64
_REUSE = "[Reused earlier read_file result for this path.]"


class ReadContext:
    """Observe completed calls only. Never answer a tool call from history."""

    def __init__(self) -> None:
        # Keep provenance, not file contents. The requested path is needed to
        # detect a symlink retargeted after the last read.
        self._reads: dict[str, tuple[ReadFileSpan, Path]] = {}

    def still_current(self, call_id: str) -> bool:
        """Do not refuse a new read when an external process changed the file."""
        record = self._reads.get(call_id)
        if not record:
            return False
        span, requested = record
        try:
            target = requested.resolve(strict=True)
            return target == span.resolved and span.fingerprint(target.stat()) == span.version
        except (OSError, RuntimeError, ValueError):
            return False

    def observe(
        self, call_id: str, name: str, params: dict, result: object, *, workspace: Path | None
    ) -> str | None:
        """Return a shadow observation, including for ranges we never project."""
        if name != "read_file":
            # Unknown tools, shell calls and writes may have changed any file.
            if name not in {"list_dir", "glob", "grep"}:
                self._reads.clear()
            return None
        if not isinstance(call_id, str) or not call_id or len(call_id) > 512:
            return None
        self._reads.pop(call_id, None)
        if (
            not isinstance(result, ReadFileText)
            or result.startswith("Error")
            or "\x00" in result
            or not isinstance(params, dict)
            or params.keys() - {"path", "offset", "limit"}
        ):
            return None
        span = result.span
        if (
            not isinstance(span.path, str)
            or type(span.offset) is not int
            or (span.limit is not None and (type(span.limit) is not int or span.limit < 1))
            or params.get("path") != span.path
            or params.get("offset", 1) != span.offset
            or params.get("limit") != span.limit
        ):
            return None
        try:
            requested = Path(span.path).expanduser()
            if workspace is not None and not requested.is_absolute():
                requested = workspace / requested
        except (OSError, RuntimeError, ValueError):
            return None

        observation = None
        for previous, _ in self._reads.values():
            if previous is span:  # Replaying a result isn't a second read.
                return None
            if previous.resolved != span.resolved or previous.version != span.version:
                continue
            if previous.offset <= span.offset and span.end <= previous.end:
                observation = "read_covered"
            elif not observation and previous.offset <= span.end and span.offset <= previous.end:
                observation = "read_overlap"
        if len(self._reads) >= _MAX_READS:
            self._reads.pop(next(iter(self._reads)))
        self._reads[call_id] = span, requested
        return observation

    def project(self, messages: list[dict]) -> list[dict]:
        """Run after trimming. Only an intact, earlier visible read can be an anchor."""
        if len(self._reads) < 2:
            return messages
        projected = messages
        visible: dict[tuple[ReadFileSpan, Path], dict] = {}
        for index, message in enumerate(messages):
            if message.get("role") != "tool" or message.get("name") != "read_file":
                continue
            call_id = message.get("tool_call_id")
            record = self._reads.get(call_id) if isinstance(call_id, str) else None
            content = message.get("content")
            if record is None or not isinstance(content, ReadFileText):
                continue
            span, _ = record
            # Summary strings, even ones retaining the original header/footer,
            # and messages from another run cannot carry this exact span.
            if content.span is not span or not span.whole:
                continue
            first = visible.setdefault(record, message)
            if first["tool_call_id"] == call_id or first["content"] != content:
                continue
            if not self.still_current(call_id):
                continue
            if projected is messages:
                projected = list(messages)
            projected[index] = {**message, "content": _REUSE}
        return projected
