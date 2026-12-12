"""Global anti-drift execution guards and resumable 429 checkpoint formatting.

These guards intercept high-confidence model drift patterns deterministically
before tool execution while avoiding false positives on legitimate workflows:
1. Installing heavy ML/scientific frameworks into the shared global `.venv`
   (while allowing isolated project venvs, conda/mamba/poetry/pixi, and
   explicit path/variable Python/pip invocations).
2. Fragmented single-file `exec` reads (`cat`, `head -n`, `sed -n`) instead of
   `read_file` (while allowing `tail`, `head -c`, pipelines, and out-of-workspace
   paths).
3. Standalone blocking `exec("sleep >= 10")` waits when `bg` tool is available
   (while allowing compound readiness checks like `sleep 5 && curl ...`).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

# Heavy ML / scientific frameworks that severely bloat or break the shared
# global workspace `.venv` and belong in an isolated project environment.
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
    "scanpy",
    "anndata",
    "nibabel",
    "simpleitk",
    "totalsegmentator",
    "nnunetv2",
})

_SHELL_META_RE = re.compile(r"[|&;<>`\n]|\$\(")
_PIP_INSTALL_RE = re.compile(
    r"(?:^|[;&|]\s*|(?:&&|\|\|)\s*|(?:timeout\s+\d+\s+|nohup\s+)*)"
    r"(?:uv\s+pip\s+install|(?:\S*python\S*\s+-m\s+)?\S*pip\d*\s+install)\b",
    re.IGNORECASE,
)
# Patterns indicating the caller is explicitly targeting an isolated/managed env
# (venv flag, env activation, conda/mamba/poetry/pipenv/pixi/uv run, or an
# explicit path/shell-variable python/pip binary).
_EXPLICIT_LOCAL_ENV_RE = re.compile(
    r"(?:"
    r"--python(?:=|\s+)|"
    r"\s-p\s+|"
    r"VIRTUAL_ENV=|"
    r"(?:source|\.)\s+\S+/bin/activate|"
    r"\b(?:conda|mamba|micromamba)\s+(?:run|activate)\b|"
    r"\b(?:poetry|pipenv|pixi|uv)\s+run\b|"
    r"(?:^|[\s\"'=])(?:/|\./|\.\./|~|\$[A-Za-z_][A-Za-z0-9_{}]*)[^\s\"']*/bin/(?:python\d*(?:\.\d+)?|pip\d*(?:\.\d+)?)\b|"
    r"(?:^|[\s;&|])\"?\$[A-Za-z_][A-Za-z0-9_{}]*\"?\s+-m\s+pip\b"
    r")",
    re.IGNORECASE,
)
_GLOBAL_VENV_HINT_RE = re.compile(r"(?:^|[\s/='\"])\.mira/(?:workspace/\.venv|venv)(?:/|\b)")
# Standalone `sleep <N>` ONLY (no trailing `&&`, `;`, `|`, or follow-up command).
_STANDALONE_SLEEP_RE = re.compile(
    r"^\s*(?:timeout\s+\d+\s+)?sleep\s+(\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


def _extract_install_packages(command: str) -> list[str]:
    """Extract normalized package names passed to a pip/uv install command."""
    match = _PIP_INSTALL_RE.search(command)
    if not match:
        return []
    tail = command[match.end():]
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
        pkg = re.split(r"[<>=!~;\[\s@]", tok, maxsplit=1)[0].strip().lower()
        if pkg and not pkg.startswith((".", "/", "http:", "https:", "git+")):
            packages.append(pkg)
    return packages


def check_global_venv_install(command: str) -> str | None:
    """Block heavy ML/scientific installs targeting the shared global `.venv`."""
    if not _PIP_INSTALL_RE.search(command):
        return None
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


def _is_outside_workspace(raw_target: str, workspace: Path | None) -> bool:
    """Return True if ``raw_target`` is an absolute path outside ``workspace``."""
    if workspace is None or not raw_target:
        return False
    if not (raw_target.startswith("/") or raw_target.startswith("~")):
        return False
    try:
        resolved_target = Path(raw_target).expanduser().resolve(strict=False)
        resolved_ws = workspace.expanduser().resolve(strict=False)
        resolved_target.relative_to(resolved_ws)
        return False
    except ValueError:
        return True


def check_exec_read_spam(command: str, *, workspace: Path | None = None) -> str | None:
    """Redirect bare single-file `cat`/`head -n`/`sed -n` exec calls to `read_file`.

    Intentionally allows:
    - `tail` (ReadFileTool does not support reading backwards from EOF),
    - `head -c` / `--bytes` (binary prefix reads),
    - shell pipelines, redirections, or multi-command scripts,
    - absolute paths outside ``workspace`` (where `read_file` may be restricted).
    """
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
        if _is_outside_workspace(tokens[1], workspace):
            return None
        return (
            "Error (Anti-Drift Guard): Use the `read_file` tool instead of `exec('cat ...')` "
            "to inspect files — `read_file` avoids shell truncation and supports line ranges."
        )

    if cmd == "head":
        # Allow byte-count reads (`head -c 256 file.bin` / `--bytes`).
        if any(
            tok == "-c" or tok.startswith("-c") or tok == "--bytes" or tok.startswith("--bytes=")
            for tok in tokens[1:]
        ):
            return None
        non_flag = [tok for tok in tokens[1:] if not tok.startswith("-")]
        target: str | None = None
        if len(non_flag) == 1:
            target = non_flag[0]
        elif len(non_flag) == 2 and non_flag[0].isdigit():
            target = non_flag[1]
        if target is not None and not _is_outside_workspace(target, workspace):
            return (
                "Error (Anti-Drift Guard): Use the `read_file` tool (with `offset`/`limit`) "
                "instead of `exec('head ...')` to inspect files."
            )

    if cmd == "sed" and "-n" in tokens[1:] and "-i" not in tokens[1:]:
        if any(re.fullmatch(r"\d+(?:,\d+)?p", tok) for tok in tokens[1:]):
            # Target file is normally the final non-flag argument.
            target_cand = tokens[-1]
            if not _is_outside_workspace(target_cand, workspace):
                return (
                    "Error (Anti-Drift Guard): Use the `read_file` tool (with `offset`/`limit`) "
                    "instead of `exec('sed -n ...')` to inspect line ranges."
                )
    return None


def check_blocking_sleep(command: str) -> str | None:
    """Redirect standalone blocking `sleep >= 10` exec calls to `bg(action='wait')`.

    Compound commands like `sleep 5 && curl http://127.0.0.1:8000/health` are allowed.
    """
    match = _STANDALONE_SLEEP_RE.match(command)
    if not match:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:
        return None
    if seconds < 10.0:
        return None
    return (
        f"Error (Anti-Drift Guard): Refused standalone blocking `exec` with `sleep {match.group(1)}` "
        "(wastes turns and risks the exec timeout). Use `bg(action='wait', job_id=...)` "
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
        workspace: Path | None = None,
    ) -> None:
        self.has_read_file = has_read_file
        self.has_bg_tool = has_bg_tool
        self.protect_global_venv = protect_global_venv
        self.workspace = workspace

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
            blocked = check_exec_read_spam(command, workspace=self.workspace)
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
    if isinstance(harness_state, dict) and harness_state.get("harness_name"):
        harness_name = harness_state.get("harness_name")
        stage = harness_state.get("current_stage") or "unknown"
        project_root = harness_state.get("project_root") or ""
        completed = harness_state.get("completed_markers") or []
        lines.append(f"- **Active Workflow Harness**: `{harness_name}` (current stage: `{stage}`)")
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
