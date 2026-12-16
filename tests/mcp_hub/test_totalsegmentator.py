"""TotalSegmentator uses uv-managed Python when no local interpreter matches."""

import sys
from types import SimpleNamespace

import pytest

from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import stdio_progress
from mira_engine.mcp_hub import totalsegmentator as ts
from mira_engine.mcp_hub.api import probe_server


def test_managed_python_settings_respect_overrides(monkeypatch):
    monkeypatch.setenv("UV_PYTHON_INSTALL_MIRROR", "https://mirror.example/python")
    monkeypatch.delenv("UV_PYTHON_DOWNLOADS", raising=False)
    env = ts.download_env({})
    assert env["UV_PYTHON_INSTALL_MIRROR"] == "https://mirror.example/python"
    assert "UV_PYTHON_DOWNLOADS" not in env
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    env = ts.download_env({"UV_PYTHON_INSTALL_MIRROR": "file:///mirror"})
    assert env["UV_PYTHON_INSTALL_MIRROR"] == "file:///mirror"
    assert env["UV_PYTHON_DOWNLOADS"] == "never"
    monkeypatch.setenv("UV_PYTHON_INSTALL_MIRROR", "https://username:key@mirror.example/python")
    assert "UV_PYTHON_INSTALL_MIRROR" not in ts.download_env({})


async def test_handshake_failure_reports_missing_interpreter_without_echoing_stderr(monkeypatch):
    # Simulate the real RC8 uv failure before the first JSON-RPC response.
    stderr = ("error: No interpreter found for Python >=3.11, <3.13 in managed installations, "
              "search path, or registry\nhint: Python downloads are set to 'never'\n")
    monkeypatch.setattr(stdio_progress, "sys", SimpleNamespace(stderr=None))
    cfg = MCPServerConfig(
        catalog_id="TotalSegmentator", command=sys.executable,
        args=["-c", f"import sys; sys.stderr.write('x'*100000 + 'private.example ' + {stderr!r}); sys.exit(2)"],
    )
    result = await probe_server(cfg, timeout=10)
    assert not result["ok"]
    assert "UV_PYTHON_DOWNLOADS" in result["error"]
    assert "private.example" not in result["error"]


@pytest.mark.parametrize(("message", "keyword"), [
    (b"error: Failed to download python-build-standalone", "Python download mirror"),
    (b"error: Failed to download https://private.example", "PyPI"),
    (b"error: No solution found when resolving tool dependencies", "architecture"),
    (b"Failed to download torch. Failed to acquire lock on the distribution cache", "cache is busy"),
    (b"Permission denied", "permissions"),
    (b"ImportError: DLL load failed", "DLL"),
    (b"Downloading async-timeout\nImportError: DLL load failed", "DLL"),
    (b"ModuleNotFoundError: No module named mcp", "SDK"),
    (b"unrelated output", ""),
])
def test_safe_hints(message, keyword):
    hint = ts.startup_hint(message)
    assert keyword in hint and "private.example" not in hint
    if not keyword:
        assert hint == ""
