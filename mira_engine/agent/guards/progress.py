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
    """Use bounded observations for feedback, never infer successful delivery."""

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
    _checkpoint: int = 0
    _failure_pending: bool = False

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
            self.reset_exploration()

    def reset_exploration(self) -> None:
        self._recent.clear()
        self._failures.clear()
        self._exploration = self._checkpoint = 0
        self._failure_pending = False

    def _cycle(self) -> bool:
        recent = list(self._recent)
        return any(
            len(recent) >= 3 * width
            and len(set(recent[-width:])) > 1
            and recent[-3 * width:] == recent[-width:] * 3
            for width in (2, 3, 4)
        )

    def exploration_checkpoint(self) -> str | None:
        """Coalesce a batch into at most one reminder on the next model request."""
        if self._failure_pending:
            # A new strategy after repeated errors supersedes earlier search advice.
            self.reset_exploration()
            return "diagnose_failure"
        count = self._exploration
        if count < 6:
            return None
        milestone = count // 15 * 15 if count >= 15 else (10 if count >= 10 else 6)
        previous = self._checkpoint
        if milestone <= previous:
            return None
        self._checkpoint = milestone
        # Pausing requires a full, uninterrupted window of known inspections.
        # A different result alone is never a reason to stop an investigation.
        if milestone >= 15 and len(self._recent) == self._recent.maxlen and (
            len({output for _, output in self._recent}) <= 3 or self._cycle()
        ):
            return "stalled_exploration"
        if milestone == 6:
            return "review_exploration"
        if previous < 10:
            return "focus_exploration"
        return None

    def observe(
        self, name: str, key: bytes, output: bytes, status: str, *, inspection: bool = False,
    ) -> str | None:
        self.calls += 1
        if status == "blocked":
            self.blocked += 1
            return None
        if not inspection or status != "ok":
            self._recent.clear()
        if status == "error":
            self.errors += 1
            self._failures.append(output)
            if len(self._failures) == 3 and len(set(self._failures)) == 1:
                self._failures.clear()
                self._failure_pending = True
                return "repeated_failure"
            return None
        self._failures.clear()
        self._failure_pending = False
        if name == "submit_result":
            self.deliveries += 1
        if name in {"write_file", "edit_file", "publish_workflow_artifact", "submit_result"}:
            self.artifact_writes += 1
        if not inspection:
            # Interleaved opaque shell commands must invalidate any pause evidence.
            # They do not erase the two advisory lookup milestones.
            if name != "exec":
                self.reset_exploration()
            return None
        if not any(previous == output for _, previous in self._recent):
            self.evidence_changes += 1
        self._recent.append((key, output))
        self._exploration += 1
        if self._cycle():
            return "pattern_loop"
        if self._exploration % 12 == 0:
            if len({digest for _, digest in self._recent}) <= 3:
                return "low_information_gain"
            return "extended_exploration"
        return None
