"""Deterministic stage bootstrap and subagent run recorder for the ``paper2mcp`` skill."""

from __future__ import annotations

import asyncio
import hashlib
import json
import platform
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from mira_engine.agent.harness.skill_harness import SkillHarnessSpec, StageSpec
from mira_engine.agent.tools.base import Tool


def default_paper2mcp_harness(skill_root: Path) -> SkillHarnessSpec:
    """Built-in declarative harness for ``paper2mcp`` (overridable via ``harness.yaml``)."""
    verify_cmd = '"{project_python}" "{skill_root}/scripts/verify_workflow.py" --project-root "{project_root}" --through '
    return SkillHarnessSpec(
        name="paper2mcp",
        skill_root=skill_root,
        state_dir=".pipeline",
        state_file="reports/agent-runs.json",
        record_subagent_runs=True,
        bootstrap_tool="paper2mcp_bootstrap",
        completion_gate=f"{verify_cmd}complete",
        max_gate_retries=4,
        stages=(
            StageSpec(
                id="bootstrap",
                title="Project, source & isolated environment scaffolding",
                markers=(
                    ".pipeline/project_setup_done",
                    ".pipeline/source_setup_done",
                    ".pipeline/workspace_setup_done",
                ),
                coordinator_mode="direct",
                prompt_hint=(
                    "Call `paper2mcp_bootstrap` once with project_dir and repo_source to scaffold directories, "
                    "pin repository identity, create the isolated project venv, and write Stage 0 markers."
                ),
            ),
            StageSpec(
                id="setup",
                title="Environment installation and tool selection",
                markers=(".pipeline/environment_and_selection_done",),
                coordinator_mode="delegate",
                required_roles=("environment", "scanner"),
                max_coordinator_exec=4,
                gate_command=f"{verify_cmd}setup",
                prompt_hint=(
                    "Spawn `environment` and `scanner` specialists concurrently via `spawn`, collect them with "
                    "`wait_subagents`, review tool selection, run verify_workflow.py --through setup, then write marker."
                ),
            ),
            StageSpec(
                id="execution",
                title="Upstream source execution and reference results",
                markers=(".pipeline/reference_execution_done",),
                coordinator_mode="delegate",
                required_roles=("executor",),
                max_coordinator_exec=4,
                gate_command=f"{verify_cmd}execution",
                prompt_hint=(
                    "Spawn parallel `executor` subagents (one per selected tutorial/example) via `spawn`, wait with "
                    "`wait_subagents`, run verify_workflow.py --through execution, then write marker."
                ),
            ),
            StageSpec(
                id="extraction_and_verification",
                title="Tool implementation followed by independent verification",
                markers=(".pipeline/implementation_and_verification_done",),
                coordinator_mode="delegate",
                required_roles=("implementer", "verifier"),
                max_coordinator_exec=4,
                gate_command=f"{verify_cmd}verification",
                prompt_hint=(
                    "Spawn `implementer` subagents per module and wait for all handoffs; then spawn fresh distinct "
                    "`verifier` subagents, collect via `wait_subagents`, run verify_workflow.py --through verification."
                ),
            ),
            StageSpec(
                id="delivery",
                title="MCP integration, runtime validation, docs & ZIP delivery",
                markers=(
                    ".pipeline/mcp_integration_done",
                    ".pipeline/runtime_validation_done",
                    ".pipeline/delivery_done",
                ),
                coordinator_mode="direct",
                gate_command=f"{verify_cmd}complete",
                prompt_hint=(
                    "Integrate verified tools, run verify_mcp_server.py in project and fresh runtime, write USAGE.md, "
                    "package dist/<repo>-mcp.zip (excluding .venv/caches), and pass verify_workflow.py --through complete."
                ),
            ),
        ),
    )


def _utc_now_z() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_route(repo_dir: Path) -> str:
    if (repo_dir / "DESCRIPTION").is_file() or any(repo_dir.glob("*.R")):
        if not any(repo_dir.glob("**/*.py")):
            return "r"
    if any(
        (repo_dir / name).is_file()
        for name in ("pyproject.toml", "setup.py", "requirements.txt", "environment.yml")
    ) or any(repo_dir.rglob("*.py")):
        return "python"
    return "cli"


def _infer_repo_name(repo_source: str) -> str:
    cleaned = repo_source.rstrip("/")
    base = cleaned.rsplit("/", 1)[-1]
    if base.endswith(".git"):
        base = base[:-4]
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    return base or "repo"


def _detect_hardware() -> dict[str, Any]:
    info: dict[str, Any] = {
        "platform": platform.system(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "accelerator": "cpu",
    }
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        info["accelerator"] = "mps"
    elif shutil.which("nvidia-smi"):
        info["accelerator"] = "cuda"
    return info


async def _run_cmd(*argv: str, cwd: Path | None = None, timeout_s: float = 180.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    text = (stdout.decode("utf-8", errors="replace") + "\n" + stderr.decode("utf-8", errors="replace")).strip()
    return proc.returncode or 0, text


def record_subagent_run(
    project_root: Path,
    *,
    run_id: str,
    role: str,
    task: str,
    agent_id: str,
    status: str,
    started_at: str,
    finished_at: str,
    owned_paths: list[str],
    report_rel: str,
    produced_files: list[str] | None = None,
    implementation_run_id: str | None = None,
    tested_files: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministically append one schema-1 host run record to ``reports/agent-runs.json``."""
    state_path = project_root / "reports" / "agent-runs.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    else:
        state = {
            "schema_version": 1,
            "route": "python",
            "repository": {"url": str(project_root), "commit": "0" * 40},
            "tutorials": [],
            "exclusions": [],
            "runs": [],
        }

    runs = state.setdefault("runs", [])
    if role == "verifier":
        impl_agents = {r.get("agent_id") for r in runs if isinstance(r, dict) and r.get("role") == "implementer"}
        if agent_id in impl_agents:
            raise ValueError(
                f"Verifier agent_id '{agent_id}' was previously used by an implementer; "
                "verifiers must run as fresh distinct agents."
            )

    report_abs = (project_root / report_rel).resolve()
    if not report_abs.is_file():
        raise FileNotFoundError(f"Expected subagent report file not found: {report_rel}")

    record: dict[str, Any] = {
        "id": run_id,
        "role": role,
        "task": task,
        "agent_id": agent_id,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "owned_paths": list(owned_paths),
        "report": report_rel,
        "report_sha256": _sha256_file(report_abs),
    }

    if produced_files:
        record["produced_files"] = {
            rel: _sha256_file((project_root / rel).resolve())
            for rel in produced_files
            if (project_root / rel).is_file()
        }
    if role == "verifier":
        if implementation_run_id:
            record["implementation_run_id"] = implementation_run_id
        if tested_files:
            record["tested_files"] = {
                rel: _sha256_file((project_root / rel).resolve())
                for rel in tested_files
                if (project_root / rel).is_file()
            }

    runs.append(record)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return record


class Paper2McpBootstrapTool(Tool):
    """Deterministic Stage 0 helper for ``paper2mcp``: scaffold workspace, repo, venv, and markers in 1 call."""

    def __init__(
        self,
        workspace_provider: Callable[[], Path],
        on_project_ready: Callable[[Path], None] | None = None,
    ) -> None:
        self._workspace_provider = workspace_provider
        self._on_project_ready = on_project_ready

    @property
    def name(self) -> str:
        return "paper2mcp_bootstrap"

    @property
    def description(self) -> str:
        return (
            "Deterministically execute Paper2MCP Stage 0 in one call: scaffold project directories, "
            "clone or copy the target repository into repo/<repo_name>/, create an isolated project venv, "
            "detect language/hardware route, write .pipeline/*_setup_done markers, and initialize "
            "reports/agent-runs.json."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "project_dir": {
                    "type": "string",
                    "description": "Output project directory (relative to current workspace or absolute).",
                },
                "repo_source": {
                    "type": "string",
                    "description": "Git repository URL or local checkout directory path.",
                },
                "repo_name": {
                    "type": "string",
                    "description": "Optional repository basename (defaults to basename of repo_source).",
                },
                "route": {
                    "type": "string",
                    "enum": ["python", "r", "cli"],
                    "description": "Optional language route override (auto-detected if omitted).",
                },
                "create_venv": {
                    "type": "boolean",
                    "description": "Create isolated Python venv inside project_dir (default true).",
                },
            },
            "required": ["project_dir", "repo_source"],
        }

    async def execute(
        self,
        project_dir: str,
        repo_source: str,
        repo_name: str | None = None,
        route: str | None = None,
        create_venv: bool = True,
        **kwargs: Any,
    ) -> str:
        ws = self._workspace_provider()
        raw_proj = Path(project_dir).expanduser()
        root = raw_proj if raw_proj.is_absolute() else (ws / raw_proj)
        root = root.resolve(strict=False)

        resolved_repo_name = (repo_name or "").strip() or _infer_repo_name(repo_source)
        # 1. Scaffold directory layout.
        subdirs = [
            ".pipeline",
            "repo",
            "notebooks",
            "src/tools",
            "tests/code",
            "tests/data",
            "tests/results",
            "tests/logs",
            "tests/summary",
            "reports",
            "tmp/inputs",
            "tmp/outputs",
            "dist",
        ]
        for rel in subdirs:
            (root / rel).mkdir(parents=True, exist_ok=True)
        (root / ".pipeline" / "project_setup_done").write_text(_utc_now_z() + "\n", encoding="utf-8")

        # 2. Setup source repository.
        repo_dest = root / "repo" / resolved_repo_name
        src_path = Path(repo_source).expanduser()
        commit_sha = ""
        if not repo_dest.exists():
            if src_path.is_dir():
                shutil.copytree(src_path, repo_dest, symlinks=True)
            else:
                code, out = await _run_cmd("git", "clone", "--depth", "1", repo_source, str(repo_dest))
                if code != 0:
                    return f"Error: git clone failed for {repo_source}: {out[:800]}"

        if (repo_dest / ".git").exists():
            code, out = await _run_cmd("git", "rev-parse", "HEAD", cwd=repo_dest)
            if code == 0 and re.fullmatch(r"[0-9a-f]{40}", out.strip().lower()):
                commit_sha = out.strip().lower()

        (root / ".pipeline" / "source_setup_done").write_text(
            json.dumps({"url": repo_source, "commit": commit_sha, "at": _utc_now_z()}, indent=2) + "\n",
            encoding="utf-8",
        )

        # 3. Detect route & hardware; create isolated project venv if Python route.
        effective_route = route if route in {"python", "r", "cli"} else _detect_route(repo_dest)
        hw = _detect_hardware()
        env_slug = re.sub(r"[^a-z0-9_-]+", "-", resolved_repo_name.lower()).strip("-") or "project"
        env_dir = root / f"{env_slug}-env"
        project_python = str(env_dir / "bin" / "python")
        venv_created = False
        if create_venv and effective_route == "python" and not (env_dir / "bin" / "python").exists():
            uv_bin = shutil.which("uv")
            if uv_bin:
                code, out = await _run_cmd(uv_bin, "venv", str(env_dir), cwd=root)
            else:
                code, out = await _run_cmd(sys.executable, "-m", "venv", str(env_dir), cwd=root)
            if code != 0:
                return f"Error: failed to create isolated venv at {env_dir}: {out[:800]}"
            venv_created = True
        elif (env_dir / "bin" / "python").exists():
            venv_created = True

        lang_payload = {
            "route": effective_route,
            "repo_name": resolved_repo_name,
            "project_env": str(env_dir) if venv_created else "",
            "project_python": project_python if venv_created else sys.executable,
            "hardware": hw,
            "recorded_at": _utc_now_z(),
        }
        (root / ".pipeline" / "language.json").write_text(
            json.dumps(lang_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (root / ".pipeline" / "workspace_setup_done").write_text(_utc_now_z() + "\n", encoding="utf-8")

        # 4. Initialize reports/agent-runs.json if not yet present.
        runs_path = root / "reports" / "agent-runs.json"
        if not runs_path.is_file():
            repo_meta: dict[str, Any] = {"url": repo_source}
            if commit_sha:
                repo_meta["commit"] = commit_sha
            runs_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "route": effective_route,
                        "repository": repo_meta,
                        "tutorials": [],
                        "exclusions": [],
                        "runs": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

        if self._on_project_ready is not None:
            self._on_project_ready(root)

        return json.dumps(
            {
                "ok": True,
                "project_root": str(root),
                "repo_path": str(repo_dest),
                "repo_name": resolved_repo_name,
                "commit": commit_sha or None,
                "route": effective_route,
                "project_env": str(env_dir) if venv_created else None,
                "project_python": project_python if venv_created else sys.executable,
                "hardware": hw,
                "markers_written": [
                    ".pipeline/project_setup_done",
                    ".pipeline/source_setup_done",
                    ".pipeline/workspace_setup_done",
                ],
                "next_stage": "Stage 1 (setup): spawn environment and scanner specialists concurrently via `spawn` and wait with `wait_subagents`.",
            },
            ensure_ascii=False,
            indent=2,
        )
