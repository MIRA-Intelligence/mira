"""TotalSegmentator uses uv-managed Python when no local interpreter matches."""

import os
import runpy
import subprocess
import sys
import sysconfig
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from mira_engine.config.schema import MCPServerConfig
from mira_engine.mcp_hub import launchers, stdio_progress
from mira_engine.mcp_hub import totalsegmentator as ts
from mira_engine.mcp_hub.api import probe_server


@pytest.mark.parametrize("inherited", [True, False])
def test_windows_service_system_directory_survives_mcp_env_filter(monkeypatch, tmp_path, inherited):
    monkeypatch.setattr(launchers, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(launchers, "detect_uv_path", lambda **kw: str(tmp_path / "uv.exe"))
    monkeypatch.setenv("SYSTEMROOT", r"D:\Windows")
    monkeypatch.setenv("MIRA_GATEWAY_TOKEN", "private")
    if inherited:
        monkeypatch.setenv("WINDIR", r"D:\Windows-override")
    else:
        monkeypatch.delenv("WINDIR", raising=False)
    for cmd, args in (("uv", ts.UV_ARGS), (str(tmp_path / "totalseg_mcp.exe"), ts.STDIO_ARGS)):
        _, _, env = launchers.resolve_stdio_launch(cmd, args, search_path=str(tmp_path))
        assert env["WINDIR"] == (r"D:\Windows-override" if inherited else r"D:\Windows")
        assert "MIRA_GATEWAY_TOKEN" not in env
        _, _, override = launchers.resolve_stdio_launch(cmd, args, {"WinDir": "custom"}, search_path=str(tmp_path))
        assert override["WinDir"] == "custom" and "WINDIR" not in override
    _, _, other = launchers.resolve_stdio_launch("uv", ["tool", "run", "other"], search_path=str(tmp_path))
    assert "WINDIR" not in other


def test_windows_bundle_does_not_inject_engine_dll_path_into_tool(monkeypatch, tmp_path):
    root = tmp_path / "Mira Engine" / "_internal"
    uv = str(root / "uv.exe")
    other = str(tmp_path / "_internal-other")
    monkeypatch.setattr(launchers, "sys", SimpleNamespace(platform="win32", _MEIPASS=str(root)))
    monkeypatch.setattr(launchers, "detect_uv_path", lambda **kw: uv)
    search_path = os.pathsep.join([str(root), str(root / "bin"), other])
    command, args, env = launchers.resolve_stdio_launch("uv", ts.UV_ARGS, search_path=search_path)
    assert command == uv and args == ts.windows_tool_args()
    before_from = ts.UV_ARGS.index("--from")
    assert args[:args.index("python")] == [
        *ts.UV_ARGS[:before_from], "--with", "msvc-runtime>=14.44,<15",
        *ts.UV_ARGS[before_from:ts.UV_ARGS.index(ts.COMMAND)],
    ]
    assert "--no-python-downloads" not in args
    assert args[-2:] == ts.STDIO_ARGS
    assert env["PATH"] == other
    _, _, explicit = launchers.resolve_stdio_launch("uv", ts.UV_ARGS, {"Path": "explicit"}, search_path=search_path)
    assert explicit["Path"] == "explicit" and "PATH" not in explicit
    _, _, different = launchers.resolve_stdio_launch("uv", ["tool", "run", "other"], search_path=search_path)
    assert different["PATH"] == search_path
    edited = [*ts.UV_ARGS, "--edit"]
    _, actual, _ = launchers.resolve_stdio_launch("uv", edited, search_path=search_path)
    assert actual == edited


@pytest.mark.parametrize("name", ["__main__", "sitecustomize"])
@pytest.mark.parametrize("intel_openmp", [False, True])
def test_windows_server_and_cli_prepare_dlls_before_torch(monkeypatch, tmp_path, name, intel_openmp):
    import ctypes

    calls = []
    fake = ModuleType("totalsegmentator_mcp.mcp_server")
    fake.main = lambda: calls.append("main")
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    monkeypatch.setenv("PYTHONPATH", "existing-path")
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    lib = tmp_path / "torch" / "lib" / "libiomp5md.dll"
    if intel_openmp:
        lib.parent.mkdir(parents=True)
        lib.touch()
    monkeypatch.setattr(sysconfig, "get_path", lambda key: str(tmp_path) if key == "platlib" else None)
    kernel = SimpleNamespace(SetDllDirectoryW=Mock(side_effect=lambda path: calls.append(path) or 1))

    def load(dll, **kwargs):
        if dll == "kernel32":
            return kernel
        calls.append((dll, kwargs["winmode"]))
        return dll

    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "add_dll_directory", lambda path: calls.append(path), raising=False)
    args = ts.windows_tool_args()
    assert args[-5:-3] == ["python", "-I"]
    entry = Path(args[-3])
    assert entry.is_file() and entry.name == "sitecustomize.py"
    assert not calls
    state = runpy.run_path(str(entry), run_name=name)
    setup = [
        None, ("wintrust.dll", 0x800), ("imagehlp.dll", 0x800), os.path.join(sys.prefix, "Scripts"),
        ("vcruntime140.dll", 0x1000), ("vcruntime140_1.dll", 0x1000), ("msvcp140.dll", 0x1000),
        ("ucrtbase.dll", 0x800),
    ]
    if intel_openmp:
        setup.append((str(lib), 0x1100))
    assert len(state["_handles"]) == len(setup) - 1
    if name == "__main__":
        assert calls == [*setup, "main"]
        assert os.environ["PYTHONPATH"].split(os.pathsep) == [str(entry.parent), "existing-path"]
        assert os.environ["PYTHONDONTWRITEBYTECODE"] == "1"
    else:
        assert calls == setup
        assert os.environ["PYTHONPATH"] == "existing-path"


def test_totalseg_cli_fresh_python_loads_bundled_hook_without_starting_server(tmp_path):
    entry = Path(ts.windows_tool_args()[-3])
    env = {**os.environ, "PYTHONPATH": str(entry.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(
        [sys.executable, "-s", "-c",
         "import sys; print(sys.modules['sitecustomize'].__file__); assert 'totalsegmentator_mcp' not in sys.modules"],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=True, timeout=15,
    )
    assert Path(result.stdout.strip()).samefile(entry)
    assert "Error in sitecustomize" not in result.stderr


def test_windows_loader_names_the_failed_dependency_without_paths(monkeypatch, tmp_path):
    import ctypes

    hook = runpy.run_path(ts.windows_tool_args()[-3])
    missing = tmp_path / "private" / "wintrust.dll"
    monkeypatch.setattr(ctypes, "WinDLL", Mock(side_effect=FileNotFoundError(str(missing))), raising=False)
    with pytest.raises(RuntimeError) as error:
        hook["_load"](str(missing), 0x800)
    message = ts.startup_hint(str(error.value).encode())
    assert "wintrust.dll" in message and "WinError 126" in message and "private" not in message
    unknown = ts.startup_hint(str(error.value).replace("wintrust", "personal").encode())
    assert "personal" not in unknown


@pytest.mark.parametrize(("code", "detail"), [
    (126, "dependencies"),
    (127, "function"),
    (193, "architecture"),
    (1114, "Initialization"),
])
def test_torch_dll_hint_reports_cause_without_leaking_paths(code, detail):
    message = (
        r'Downloading async-timeout' "\n"
        r'OSError: [WinError %d] Failed. Error loading "C:\Users\private\uv\cache\site-packages'
        r'\torch\lib\libiomp5md.dll" or one of its dependencies.' % code
    ).encode()
    hint = ts.startup_hint(message)
    assert f"WinError {code}" in hint and "libiomp5md.dll" in hint and detail in hint
    assert "private" not in hint and "\\" not in hint
    if code != 193:
        assert "architecture" not in hint
    unknown = ts.startup_hint(message.replace(b"libiomp5md.dll", b"personal-identifier.dll"))
    assert f"WinError {code}" in unknown and "personal" not in unknown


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
