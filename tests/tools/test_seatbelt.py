"""Tests for the macOS Seatbelt backend (mira_engine.agent.tools.sandbox)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mira_engine.agent.tools import sandbox
from mira_engine.agent.tools.sandbox import (
    SandboxSpec,
    SeatbeltBackend,
    get_backend,
    seatbelt_profile,
)


def _mira_home() -> Path:
    return Path(os.environ["MIRA_HOME"]).resolve()


def _subpath(path: Path) -> str:
    # SBPL string literals escape both quotes and Windows path separators.
    return f"(subpath {json.dumps(os.path.realpath(path))})"


@pytest.fixture(autouse=True)
def _seatbelt_platform(monkeypatch) -> None:
    if not hasattr(os, "confstr"):
        # Profile generation is portable except for the macOS xcrun cache lookup.
        monkeypatch.setattr(sandbox, "_xcrun_cache", lambda: [])


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "projects" / "demo"
    path.mkdir(parents=True)
    return path.resolve()


def _last_rule_for(profile: str, path: Path) -> str:
    """The last rule that names ``path`` exactly (the one that wins for it)."""
    needle = _subpath(path)
    return [line for line in profile.splitlines() if needle in line][-1]


class TestProfile:
    def test_starts_from_deny_default(self, workspace: Path) -> None:
        profile = seatbelt_profile(SandboxSpec.build(workspace))
        assert profile.startswith("(version 1)\n(deny default)\n")

    def test_workspace_is_writable(self, workspace: Path) -> None:
        profile = seatbelt_profile(SandboxSpec.build(workspace))
        assert _last_rule_for(profile, workspace).startswith("(allow file-read* file-write*")

    def test_mira_home_and_private_data_are_denied(self, workspace: Path) -> None:
        profile = seatbelt_profile(SandboxSpec.build(workspace))
        for path in (_mira_home(), *sandbox.private_dirs()):
            assert _last_rule_for(profile, path).startswith("(deny file-read* file-write*")

    def test_credentials_are_denied_last(self, workspace: Path) -> None:
        profile = seatbelt_profile(SandboxSpec.build(workspace))
        ssh = Path(os.environ.get("HOME") or Path.home()) / ".ssh"
        rules = profile.splitlines()
        credentials = next(i for i, rule in enumerate(rules) if rule.startswith("(deny") and _subpath(ssh) in rule)
        assert credentials > rules.index(_last_rule_for(profile, workspace))

    def test_network(self, workspace: Path) -> None:
        full = seatbelt_profile(SandboxSpec.build(workspace))
        none = seatbelt_profile(SandboxSpec.build(workspace, network="none"))
        assert "(allow network*)" in full and "(allow network" not in none
        # DNS lookups go through mDNSResponder, a side channel without network.
        assert "com.apple.dnssd.service" in full and "com.apple.dnssd.service" not in none

    def test_keychain_service_is_not_reachable(self, workspace: Path) -> None:
        assert "com.apple.SecurityServer" not in seatbelt_profile(SandboxSpec.build(workspace))

    def test_private_session_cannot_write_uv_dirs(self, workspace: Path, monkeypatch, tmp_path: Path) -> None:
        cache = tmp_path / "uv-cache"
        cache.mkdir()
        monkeypatch.setenv("UV_CACHE_DIR", str(cache))
        spec = SandboxSpec.build(workspace)
        assert _last_rule_for(seatbelt_profile(spec), cache).startswith("(allow file-read* file-write*")
        private = SandboxSpec(workspace=workspace, private=True)
        assert _last_rule_for(seatbelt_profile(private), cache).startswith("(allow file-read* ")
        assert "file-write" not in _last_rule_for(seatbelt_profile(private), cache)

    def test_protected_engine_state_is_read_only(self, workspace: Path) -> None:
        state = workspace / ".mira"
        spec = SandboxSpec(workspace=workspace, private=True, protect=(state,))
        assert _last_rule_for(seatbelt_profile(spec), state) == f"(deny file-write* {_subpath(state)})"

    def test_workspace_containing_mira_home_masks_again(self, tmp_path: Path, monkeypatch) -> None:
        home = tmp_path / "home"
        mira_home = home / ".mira"
        mira_home.mkdir(parents=True)
        monkeypatch.setenv("MIRA_HOME", str(mira_home))
        profile = seatbelt_profile(SandboxSpec.build(home))
        rules = profile.splitlines()
        workspace_rule = rules.index(_last_rule_for(profile, home.resolve()))
        assert any(f"(deny file-read* file-write* {_subpath(mira_home)})" == rule
                   for rule in rules[workspace_rule:])

    def test_quotes_are_escaped(self, tmp_path: Path) -> None:
        odd = tmp_path / 'a "quoted" dir'
        if os.name != "nt":  # Windows cannot create this name; profile generation needs only the path.
            odd.mkdir()
        profile = seatbelt_profile(SandboxSpec.build(odd))
        assert '\\"quoted\\"' in profile


class TestArgv:
    def test_runs_in_cwd_inside_the_workspace(self, workspace: Path) -> None:
        sub = workspace / "src"
        sub.mkdir()
        argv, _ = SeatbeltBackend().argv(SandboxSpec.build(workspace), sub, {})
        assert argv[:2] == [sandbox.SANDBOX_EXEC, "-p"]
        assert argv[-1] == str(sub)

    def test_cwd_outside_workspace_falls_back(self, workspace: Path, tmp_path: Path) -> None:
        argv, _ = SeatbeltBackend().argv(SandboxSpec.build(workspace), tmp_path, {})
        assert argv[-1] == str(workspace)

    def test_home_and_tmp_point_into_the_sandbox_dir(self, workspace: Path) -> None:
        _, env = SeatbeltBackend().argv(SandboxSpec.build(workspace), None, {"HOME": "/Users/ada"})
        assert env["HOME"] == str(_mira_home() / "sandbox" / "home")
        assert env["TMPDIR"].startswith(str(_mira_home() / "sandbox" / "tmp"))
        _, private = SeatbeltBackend().argv(SandboxSpec(workspace=workspace, private=True), None, {})
        other_workspace = workspace.parent / "other"
        _, other = SeatbeltBackend().argv(SandboxSpec(workspace=other_workspace, private=True), None, {})
        for key in ("HOME", "TMPDIR"):
            assert Path(private[key]).is_dir()
            assert private[key] != other[key] and private[key] != env[key]

    def test_registered(self) -> None:
        assert isinstance(get_backend("seatbelt"), SeatbeltBackend)

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    def test_unavailable_off_macos(self, monkeypatch, platform: str) -> None:
        monkeypatch.setattr(sys, "platform", platform)
        sandbox.reset_probe_cache()
        ok, reason = SeatbeltBackend().available()
        sandbox.reset_probe_cache()
        assert not ok and "macOS" in reason


# ── real sandbox-exec (macOS) ─────────────────────────────────────────

_REAL = sys.platform == "darwin" and os.path.exists(sandbox.SANDBOX_EXEC)


def _run(spec: SandboxSpec, script: str) -> subprocess.CompletedProcess:
    argv, env = SeatbeltBackend().argv(spec, None, {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                                    "HOME": os.environ.get("HOME", "")})
    return subprocess.run([*argv, "bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env=env, cwd=spec.workspace, check=False)


@pytest.mark.skipif(not _REAL, reason="needs macOS sandbox-exec")
class TestRealSeatbelt:
    @pytest.fixture(autouse=True)
    def _require_working_seatbelt(self) -> None:
        sandbox.reset_probe_cache()
        ok, reason = SeatbeltBackend().available()
        if not ok:
            if os.environ.get("MIRA_REQUIRE_SEATBELT"):
                pytest.fail(f"sandbox-exec unavailable: {reason}")
            pytest.skip(reason)

    def test_workspace_writable_and_secrets_hidden(self, workspace: Path) -> None:
        mira_home = _mira_home()
        (mira_home / "runtime").mkdir(parents=True, exist_ok=True)
        (mira_home / "config.json").write_text('{"secret": "sk-test"}')
        (mira_home / "runtime" / "gateway-token").write_text("tok-test")
        result = _run(SandboxSpec.build(workspace),
                      f"echo hi > out.txt && cat {mira_home}/config.json; "
                      f"cat {mira_home}/runtime/gateway-token; ls -A {mira_home}; echo done")
        assert (workspace / "out.txt").read_text() == "hi\n"
        assert "sk-test" not in result.stdout and "tok-test" not in result.stdout
        assert result.stdout.strip().endswith("done")

    def test_mind_is_hidden_even_when_passed_as_an_extra_dir(self, workspace: Path) -> None:
        mind = _mira_home() / "mind"
        mind.mkdir(parents=True, exist_ok=True)
        (mind / "USER.md").write_text("# User\n- Name: Ada")
        result = _run(SandboxSpec.build(workspace, extra_read_only=[mind]), f"cat {mind}/USER.md")
        assert result.returncode != 0
        assert "Ada" not in result.stdout

    def test_other_directories_are_invisible(self, workspace: Path, tmp_path: Path) -> None:
        private = tmp_path / "private"
        private.mkdir()
        (private / "notes.txt").write_text("private")
        result = _run(SandboxSpec.build(workspace), f"cat {private}/notes.txt")
        assert result.returncode != 0
        assert "private" not in result.stdout

    def test_the_real_home_and_its_credentials_are_hidden(self, workspace: Path) -> None:
        home = os.environ.get("HOME") or str(Path.home())
        script = (f'for d in {home} {home}/.ssh {home}/Library/Keychains; do '
                  'ls -A "$d" >/dev/null 2>&1 && echo "visible $d"; done; echo checked')
        assert _run(SandboxSpec.build(workspace), script).stdout == "checked\n"

    def test_read_only_paths_cannot_be_written(self, workspace: Path, tmp_path: Path) -> None:
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "data.txt").write_text("data")
        result = _run(SandboxSpec.build(workspace, read_only_paths=[str(shared)]),
                      f"cat {shared}/data.txt && ! touch {shared}/new 2>/dev/null")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "data"
        assert not (shared / "new").exists()

    def test_network_none_blocks_connections_and_dns(self, workspace: Path) -> None:
        script = ("python3 - <<'EOF'\n"
                  "import socket\n"
                  "for target in (lambda: socket.create_connection(('1.1.1.1', 80), timeout=3),\n"
                  "               lambda: socket.getaddrinfo('example.com', 80)):\n"
                  "    try:\n"
                  "        target(); print('open')\n"
                  "    except OSError as exc:\n"
                  "        print('blocked', exc.errno)\n"
                  "EOF")
        result = _run(SandboxSpec.build(workspace, network="none"), script)
        assert result.stdout.split("\n").count("open") == 0, result.stdout + result.stderr
        assert result.stdout.count("blocked") == 2

    def test_home_persists_between_commands(self, workspace: Path) -> None:
        spec = SandboxSpec.build(workspace)
        assert _run(spec, "mkdir -p ~/.cache/demo && echo kept > ~/.cache/demo/x").returncode == 0
        assert _run(spec, "cat ~/.cache/demo/x").stdout == "kept\n"

    def test_tmpdir_is_writable(self, workspace: Path) -> None:
        script = 'python3 -c "import tempfile; f = tempfile.NamedTemporaryFile(\'w\', delete=False); f.write(\'t\')"' + \
            ' && cat "$TMPDIR"/tmp* && echo'
        result = _run(SandboxSpec.build(workspace), script)
        assert result.stdout == "t\n", result.stderr

    def test_vault_and_private_logs_inside_the_workspace_are_hidden(self, workspace: Path) -> None:
        from mira_engine.config.schema import VaultConfig
        from mira_engine.security import outbound, vault

        inner = workspace / "patients"
        inner.mkdir()
        (inner / "case.txt").write_text("张三")
        log = workspace / ".mira" / "sessions" / "ui_chat-a.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"role": "user", "content": "李四"}, ensure_ascii=False) + "\n")
        outbound.mark_private(session_key="ui:chat-a")
        vault.configure(VaultConfig(paths=[str(inner)]))
        try:
            result = _run(SandboxSpec.build(workspace), f"cat {inner}/case.txt; cat {log}; echo done")
        finally:
            vault.configure(None)
        assert "张三" not in result.stdout and "李四" not in result.stdout
        assert result.stdout.strip().endswith("done")

    async def test_private_turn_runs_offline_without_asking(self, workspace: Path) -> None:
        from mira_engine.agent.tools.shell import ExecTool
        from mira_engine.security import outbound

        tool = ExecTool(working_dir=str(workspace))
        token = outbound.set_turn(outbound.TurnScope(session_key="ui:a", channel="ui", chat_id="a",
                                                     sensitivity="sensitive", write_root=str(workspace)))
        try:
            assert tool.outbound_request({"command": "curl https://example.com"}) is None
            out = await tool.execute(command="python3 -c \"import socket; socket.create_connection(('1.1.1.1', 80), 3)\"")
        finally:
            outbound.current_turn.reset(token)
        assert "Exit code: 1" in out and "PermissionError" in out, out

    async def test_chat_upgraded_in_place_keeps_exec_outputs_and_hides_them_from_other_chats(self, workspace):
        from mira_engine.agent.tools.shell import ExecTool
        from mira_engine.chats import ensure_chat_workdir
        from mira_engine.security import outbound

        folder = ensure_chat_workdir(workspace, "chat-a")
        (folder / "input.txt").write_text("patient-private-input", encoding="utf-8")
        tool = ExecTool(working_dir=str(workspace))
        tool.set_default_cwd(folder)
        token = outbound.set_turn(outbound.TurnScope(
            session_key="ui:chat-a", channel="ui", chat_id="chat-a", write_root=str(folder),
        ))
        try:
            assert outbound.upgrade_turn("read the vault").write_root == str(folder)
            result = await tool.execute(command="cat input.txt > result.txt")
            assert (folder / "result.txt").read_text() == "patient-private-input", result
            outbound.set_turn(outbound.TurnScope(session_key="ui:other", channel="ui", chat_id="other"))
            result = await ExecTool(working_dir=str(workspace), sandbox="seatbelt").execute(
                command="cat chats/chat-a/result.txt",
            )
            assert "patient-private-input" not in result and "Operation not permitted" in result
        finally:
            outbound.current_turn.reset(token)

    async def test_normal_session_cannot_read_the_send_log(self, workspace: Path) -> None:
        from mira_engine.agent.tools.shell import ExecTool

        log = _mira_home() / "private" / "send-log" / "2026-01-01.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"payload": "patient Ada"}\n')
        out = await ExecTool(working_dir=str(workspace), sandbox="seatbelt").execute(command=f"cat {log}")
        assert "patient Ada" not in out and "Operation not permitted" in out
