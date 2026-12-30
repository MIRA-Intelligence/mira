# -*- mode: python ; coding: utf-8 -*-

import os
import re
import subprocess
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata, get_package_paths


# Optional: a pre-fetched ``uv`` binary placed under ``bundled/`` (see
# scripts/fetch_uv.py). When present, PyInstaller embeds it next to the
# main executable so ``mira_engine.runtime.python_env.detect_uv`` can find
# it via ``sys._MEIPASS`` even on machines without ``uv`` on PATH.
_UV_BINARY_NAME = "uv.exe" if sys.platform == "win32" else "uv"
_BUNDLED_UV = Path(SPECPATH) / "bundled" / _UV_BINARY_NAME  # noqa: F821 - SPECPATH is injected by PyInstaller
_extra_binaries = [(str(_BUNDLED_UV), ".")] if _BUNDLED_UV.exists() else []
# uv runs this file with its own Python, outside the frozen archive.
_totalseg_dir = "mira_engine/mcp_hub/_totalseg_windows"
_totalseg_data = [(f"{_totalseg_dir}/sitecustomize.py", _totalseg_dir)] if sys.platform == "win32" else []

# LiteLLM's native extension imports host callbacks (including model_cost) by
# name. Scan the wheel without importing LiteLLM. Older wheels have no host/.
_site, _litellm = get_package_paths("litellm")
_litellm_hosts = [
    ".".join(path.relative_to(_site).with_suffix("").parts)
    for path in sorted((Path(_litellm) / "rust_bridge" / "host").rglob("*.py"))
    if path.name != "__init__.py"
]


# A frozen Engine ships the public text, without the documentation website.
subprocess.run([sys.executable, str(Path(SPECPATH) / 'scripts/sync_mira_faq.py')], check=True)


a = Analysis(
    ['scripts/mira_engine_entry.py'],
    pathex=[],
    binaries=_extra_binaries,
    datas=(
        collect_data_files('litellm')
        + collect_data_files('jieba')
        + collect_data_files(
            'mira_engine',
            includes=[
                'templates/**/*',
                'builtin_skills/**/*',
                'skills/builtin_skills/**/*',
            ],
            # Workflow helpers run as external files, not as imports from PYZ.
            include_py_files=True,
            excludes=['**/__pycache__/**', '**/*.pyc', '**/*.pyo'],
        )
        + copy_metadata('mira-engine')
        + _totalseg_data
    ),
    # The certifi hook collects cacert.pem for machines without the
    # OpenSSL trust paths compiled into the build runner's Python.
    hiddenimports=['mira_engine.channels.ui', 'tiktoken_ext.openai_public', 'certifi', *_litellm_hosts],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Mira Server runs from a pip install on Linux hosts, never from the desktop bundle.
    excludes=['mira_server', 'pam'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

_exe_kwargs = {
    "name": "mira-engine",
    "debug": False,
    "bootloader_ignore_signals": False,
    "strip": False,
    "upx": True,
    "upx_exclude": [],
    "runtime_tmpdir": None,
    "console": True,
    "disable_windowed_traceback": False,
    "argv_emulation": False,
    "target_arch": None,
    "codesign_identity": None,
    "entitlements_file": None,
}

# Opt in only for the desktop payload. Standalone Mac downloads remain one file.
mac_bundle = sys.platform == "darwin" and os.environ.get("MIRA_MACOS_ONEDIR") == "1"
if sys.platform == "win32" or mac_bundle:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        **_exe_kwargs,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=True,
        upx_exclude=[],
        name="mira-engine",
    )
    if sys.platform == "win32":
        # Some Windows wheels ship tiktoken's text tables with CRLF. Its
        # integrity check expects LF and otherwise deletes the cache and
        # retries the download. Only normalize the copies in the bundle.
        _tokenizers = Path(DISTPATH) / "mira-engine/_internal/litellm/litellm_core_utils/tokenizers"
        for table in _tokenizers.glob("*"):
            if table.is_file() and re.fullmatch(r"[0-9a-f]{40}", table.name):
                data = table.read_bytes()
                if b"\r\n" in data:
                    table.write_bytes(data.replace(b"\r\n", b"\n"))
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        **_exe_kwargs,
    )
