from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from mira_engine.agent.tools.hub import HubSearchTool
from mira_engine.bus.queue import MessageBus
from mira_engine.channels.manager import ChannelManager
from mira_engine.channels.weixin import WeixinChannel, WeixinConfig
from mira_engine.cli import agent_service as svc_mod
from mira_engine.cli import onboard as onboard_mod
from mira_engine.config.schema import Config, DiscordConfig, MochatConfig
from mira_server.usage import UsageMeter, _MAX_SSE_LINE


@pytest.mark.asyncio
async def test_weixin_channel_has_transcribe_audio_and_degrades_gracefully(tmp_path: Path) -> None:
    audio = tmp_path / "voice.silk"
    audio.write_bytes(b"fake-audio")
    ch = WeixinChannel(WeixinConfig(enabled=True, allow_from=["*"]), MessageBus())
    assert hasattr(ch, "transcribe_audio")
    result = await ch.transcribe_audio(str(audio))
    assert result is None or isinstance(result, str)


def test_discord_and_mochat_configs_have_required_defaults_and_nested_ns() -> None:
    d = DiscordConfig(enabled=True)
    d_ns = ChannelManager._to_ns(d)
    assert d_ns.token == ""
    assert d_ns.gateway_url.startswith("wss://")
    assert isinstance(d_ns.intents, int)
    assert d_ns.group_policy in ("open", "mention")

    m = MochatConfig(enabled=True)
    m_ns = ChannelManager._to_ns(m)
    assert m_ns.claw_token == ""
    assert isinstance(m_ns.sessions, list)
    assert isinstance(m_ns.panels, list)
    assert isinstance(m_ns.socket_disable_msgpack, bool)
    assert isinstance(m_ns.watch_limit, int)
    assert isinstance(m_ns.mention.require_in_groups, bool)


def test_channel_manager_passes_workspace_restrictions_to_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class _FakeMatrix:
        def __init__(self, config, bus, **kwargs):
            self.config = config
            captured["kwargs"] = kwargs

    import mira_engine.channels.registry as reg

    monkeypatch.setattr(reg, "discover_enabled", lambda _names: {"matrix": _FakeMatrix})
    cfg = Config.model_validate({
        "agents": {"defaults": {"workspace": str(tmp_path)}},
        "tools": {"restrictToWorkspace": True},
        "channels": {"matrix": {"enabled": True}},
    })
    ChannelManager(cfg, MessageBus())
    assert captured["kwargs"]["restrict_to_workspace"] is True
    assert Path(captured["kwargs"]["workspace"]) == tmp_path


def test_hub_search_tool_declares_outbound_request() -> None:
    tool = HubSearchTool()
    req = tool.outbound_request({"query": "single-cell"})
    assert req is not None
    assert req.tool == "hub_search"
    assert "hub.mira-intelligence.com" in req.target


def test_onboard_field_type_info_unwraps_typing_optional() -> None:
    class _M(BaseModel):
        count: Optional[int] = None
        flag: Optional[bool] = None

    assert onboard_mod._get_field_type_info(_M.model_fields["count"]).type_name == "int"
    assert onboard_mod._get_field_type_info(_M.model_fields["flag"]).type_name == "bool"


def test_systemd_manager_writes_env_and_uses_timeout_and_doctor_checks_mira_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = svc_mod.AgentPaths.for_home(tmp_path)
    mgr = svc_mod.SystemdUserServiceManager(paths=paths)
    recorded_kwargs: list[dict] = []

    def fake_run(cmd, **kwargs):
        recorded_kwargs.append(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(svc_mod.subprocess, "run", fake_run)
    mgr._run_systemctl("status", "mira.service")
    assert recorded_kwargs and recorded_kwargs[0].get("timeout") is not None

    cfg_file = tmp_path / "cfg" / "config.json"
    mgr._write_unit("127.0.0.1", 18790, home=str(tmp_path), config_path=str(cfg_file))
    unit_text = paths.systemd_unit.read_text(encoding="utf-8")
    assert f"MIRA_CONFIG_PATH={cfg_file}" in unit_text
    assert f"HOME={tmp_path}" in unit_text

    looked_up: list[str] = []
    monkeypatch.setattr(svc_mod, "_current_version", lambda pkg: (looked_up.append(pkg), "0.5.2")[1])
    mgr.doctor()
    assert "mira-engine" in looked_up


def test_usage_meter_skips_remainder_of_oversized_sse_line() -> None:
    meter = UsageMeter("text/event-stream")
    # Oversized single line containing a fake `data: {...}` tail after _MAX_SSE_LINE bytes.
    meter.feed(b"data: " + b"x" * (_MAX_SSE_LINE + 10))
    # Tail of the SAME line (still no leading newline) must NOT be parsed as a fresh event!
    meter.feed(b'data: {"usage": {"prompt_tokens": 999, "completion_tokens": 999}}\n')
    assert meter.result() is None

    # A subsequent normal line after the newline MUST be parsed cleanly.
    meter.feed(b'data: {"usage": {"prompt_tokens": 12, "completion_tokens": 8}}\n')
    counts = meter.result()
    assert counts is not None
    assert (counts.input_tokens, counts.output_tokens, counts.total_tokens) == (12, 8, 20)


@pytest.mark.asyncio
async def test_mira_server_engine_stop_marks_stopping_before_spawner_returns(tmp_path: Path) -> None:
    from mira_server.engines import EngineHandle, EngineManager, RUNNING, STOPPING
    from mira_server.store import Store

    # This exercises the stop transition, not the Linux server's directory ownership.
    store = Store(":memory:")
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()

    class _SlowSpawner:
        async def stop(self, identity):
            stop_started.set()
            await release_stop.wait()

    mgr = EngineManager(spawner=_SlowSpawner(), store=store, idle_timeout=600)  # type: ignore[arg-type]
    identity = SimpleNamespace(name="alice", uid=1000, gid=1000, home=str(tmp_path))
    engine = mgr.get("alice")
    engine.identity = identity  # type: ignore[assignment]
    engine.handle = EngineHandle(port=19000, token="t" * 24, pid=42, version="0.5.2", started=True)
    engine.state = RUNNING

    stop_task = asyncio.create_task(mgr.stop(identity))  # type: ignore[arg-type]
    await asyncio.wait_for(stop_started.wait(), timeout=2)
    assert engine.state == STOPPING
    release_stop.set()
    await asyncio.wait_for(stop_task, timeout=2)
    store.close()
