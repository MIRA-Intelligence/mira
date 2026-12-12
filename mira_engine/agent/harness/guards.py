"""Global anti-drift execution guards and resumable 429 checkpoint formatting.

These guards intercept common weak/fast-model drift patterns deterministically
before tool execution:
1. Installing heavy/project-specific packages into the shared global `.venv`.
2. Fragmented single-file `exec` reads (`cat`/`head`/`tail`/`sed -n`) instead of
   `read_file`.
3. Blocking `exec("sleep N")` loops instead of `bg(action="wait")`.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

# Heavy or domain-specific packages that belong in a project-local venv, never
# in the shared global workspace `.venv`.
_HEAVY_PACKAGES: frozenset[str] = frozenset({
    "torch",
    "torchvision",
    "torchaudio",
    "tensorflow",
    "tensorflow-cpu",
    "tensorflow-gpu",
    "keras",
    "jax",
    "jaxlib",
    "monai",
    "transformers",
    "diffusers",
    "accelerate",
    "vllm",
    "deepspeed",
    "bitsandbytes",
    "timm",
    "ultralytics",
    "pymupdf",
    "fitz",
    "opencv-python",
    "opencv-python-headless",
    "opencv-contrib-python",
    "scipy",
    "scikit-learn",
    "scikit-image",
    "scanpy",
    "anndata",
    "nibabel",
    "simpleitk",
    "totalsegmentator",
    "nnunetv2",
    "rdkit",
    "biopython",
    "pydicom",
    "lightgbm",
    "xgboost",
    "catboost",
})

_SHELL_META_RE = re.compile(r"[|&;<>`\n]|\$\(")
_PIP_INSTALL_RE = re.compile(
    r"(?:^|[;&|]\s*|(?:&&|\|\|)\s*|(?:timeout\s+\d+\s+|nohup\s+)*)"
    r"(?:uv\s+pip\s+install|(?:\S*python\S*\s+-m\s+)?\S*pip\d*\s+install)\b",
    re.IGNORECASE,
)
_EXPLICIT_LOCAL_ENV_RE = re.compile(
    r"(?:--python(?:=|\s+)|\s-p\s+|VIRTUAL_ENV=|(?:source|\.)\s+\S+/bin/activate|"
    r"(?:[A-Za-z0-9_./~$-]+(?:env|venv))/bin/(?:python\d*|pip\d*))",
    re.IGNORECASE,
)
_GLOBAL_VENV_HINT_RE = re.compile(r"(?:^|[\s/='\"])\.mira/(?:workspace/\.venv|venv)(?:/|\b)")
_SLEEP_LEAD_RE = re.compile(
    r"^\s*(?:timeout\s+\d+\s+)?sleep\s+(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def _extract_install_packages(command: str) -> list[str]:
    """Extract normalized package names passed to a pip/uv install command."""
    match = _PIP_INSTALL_RE.search(command)
    if not match:
        return []
    tail = command[match.end():]
    # Stop at the next shell separator.
    tail = re.split(r"[;&|\n]", tail, maxsplit=1)[0]
    try:
        tokens = shlex.split(tail)
    except ValueError:
        tokens = tail.split()

    packages: list[str] = []
    skip_next = False
    value_flags = {
        "-p", "--python", "-r", "--requirement", "-c", "--constraint",
        "-i", "--index-url", "--extra-index-url", "-f", "--find-links",
        "-t", "--target", "--prefix", "--cache-dir",
    }
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in value_flags:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        # Strip version specifiers / extras: "torch[cuda]>=2.0" -> "torch"
        pkg = re.split(r"[<>=!~;\[\s@]", tok, maxsplit=1)[0].strip().lower()
        if pkg and not pkg.startswith((".", "/", "http:", "https:", "git+")):
            packages.append(pkg)
    return packages


def check_global_venv_install(command: str) -> str | None:
    """Block heavy/project-specific pip installs targeting the global `.venv`."""
    if not _PIP_INSTALL_RE.search(command):
        return None
    # Allow when an isolated non-global venv is explicitly targeted.
    if _EXPLICIT_LOCAL_ENV_RE.search(command) and not _GLOBAL_VENV_HINT_RE.search(command):
        return None

    pkgs = _extract_install_packages(command)
    heavy = [pkg for pkg in pkgs if pkg in _HEAVY_PACKAGES]
    if not heavy:
        return None

    listed = ", ".join(sorted(set(heavy)))
    return (
        f"Error (Global Environment Guard): Refused installing heavy/project-specific "
        f"package(s) ({listed}) into the shared global workspace .venv. "
        "Create an isolated project venv with `uv venv <project_dir>/<name>-env` and "
        "install into it using `uv pip install --python <project_dir>/<name>-env/bin/python ...`."
    )


def check_exec_read_spam(command: str) -> str | None:
    """Redirect simple single-file `cat`/`head`/`tail`/`sed -n` exec calls to `read_file`."""
    stripped = command.strip()
    if not stripped or _SHELL_META_RE.search(stripped):
        return None
    try:
        tokens = shlex.split(stripped)
    except ValueError:
        return None
    if len(tokens) < 2:
        return None

    cmd = tokens[0]
    if cmd == "cat" and len(tokens) == 2 and not tokens[1].startswith("-"):
        return (
            "Error (Anti-Drift Guard): Use the `read_file` tool instead of `exec('cat ...')` "
            "to inspect files — `read_file` avoids shell truncation and supports line ranges."
        )
    if cmd in {"head", "tail"}:
        # e.g. `head -120 file`, `head -n 120 file`, `tail -n 50 file`
        non_flag = [tok for tok in tokens[1:] if not tok.startswith("-")]
        if len(non_flag) == 1 or (len(non_flag) == 2 and non_flag[0].isdigit()):
            return (
                f"Error (Anti-Drift Guard): Use the `read_file` tool (with `offset`/`limit`) "
                f"instead of `exec('{cmd} ...')` to inspect files."
            )
    if cmd == "sed" and "-n" in tokens[1:] and "-i" not in tokens[1:]:
        # Only redirect simple line-range print `sed -n '120,400p' file`.
        if any(re.fullmatch(r"\d+(?:,\d+)?p", tok) for tok in tokens[1:]):
            return (
                "Error (Anti-Drift Guard): Use the `read_file` tool (with `offset`/`limit`) "
                "instead of `exec('sed -n ...')` to inspect line ranges."
            )
    return None


def check_blocking_sleep(command: str) -> str | None:
    """Redirect blocking `sleep >= 5` exec calls to `bg(action='wait')`."""
    match = _SLEEP_LEAD_RE.match(command)
    if not match:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:
        return None
    if seconds < 5.0:
        return None
    return (
        f"Error (Anti-Drift Guard): Refused blocking `exec` with `sleep {match.group(1)}` "
        "(wastes turns and risks the 60s exec timeout). Use `bg(action='wait', job_id=...)` "
        "or `bg(action='tail', job_id=...)` to monitor background jobs."
    )


class GlobalAntiDriftGuard:
    """Callable `ToolRegistry` execution guard enforcing global anti-drift rules."""

    def __init__(
        self,
        *,
        has_read_file: bool = True,
        has_bg_tool: bool = True,
        protect_global_venv: bool = True,
    ) -> None:
        self.has_read_file = has_read_file
        self.has_bg_tool = has_bg_tool
        self.protect_global_venv = protect_global_venv

    async def __call__(self, name: str, params: dict[str, Any]) -> str | None:
        if name != "exec":
            return None
        command = params.get("command")
        if not isinstance(command, str) or not command.strip():
            return None

        if self.protect_global_venv:
            blocked = check_global_venv_install(command)
            if blocked is not None:
                return blocked
        if self.has_bg_tool:
            blocked = check_blocking_sleep(command)
            if blocked is not None:
                return blocked
        if self.has_read_file:
            blocked = check_exec_read_spam(command)
            if blocked is not None:
                return blocked
        return None


def format_rate_limit_checkpoint(
    *,
    error_text: str,
    harness_state: dict[str, Any] | None = None,
    workspace: Path | None = None,
) -> str:
    """Append a concise, resumable checkpoint block when a turn stops on 429/rate-limit."""
    lines: list[str] = [error_text.rstrip(), "", "---", "### Resume Checkpoint"]
    if isinstance(harness_state, dict) and harness_state.get("skill_name"):
        skill = harness_state.get("skill_name")
        stage = harness_state.get("current_stage") or "unknown"
        project_root = harness_state.get("project_root") or ""
        completed = harness_state.get("completed_markers") or []
        lines.append(f"- **Active Skill Harness**: `{skill}` (current stage: `{stage}`)")
        if project_root:
            lines.append(f"- **Project Directory**: `{project_root}`")
        if completed:
            lines.append(f"- **Completed Markers**: {', '.join(f'`{m}`' for m in completed)}")
        lines.append(
            "- **How to Resume**: Switch to a less saturated model/provider or wait a moment, "
            "then reply `continue` — the harness will automatically resume at the current stage "
            "without redoing completed setup."
        )
    else:
        if workspace is not None:
            lines.append(f"- **Workspace**: `{workspace}`")
        lines.append(
            "- **How to Resume**: Switch models or retry after cooldown and reply `continue` "
            "to resume from the saved workspace state."
        )
    return "\n".join(lines)
