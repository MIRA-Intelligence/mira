"""Bootstrap the Windows TotalSegmentator server and its Python CLI workers.

uv executes this file directly with -I. Only the server's children get this
directory on PYTHONPATH so their fresh interpreters run the same DLL setup.
"""

import ctypes
import os
import sys
import sysconfig


def _load(name, mode):
    try:
        return ctypes.WinDLL(name, winmode=mode)
    except OSError as exc:
        # ctypes sometimes reports FileNotFoundError without a Windows code.
        code = getattr(exc, "winerror", None)
        if not code and not isinstance(exc, FileNotFoundError):
            raise
        code = code or 126
        raise RuntimeError(f"TotalSegmentator DLL setup: {os.path.basename(name)} [WinError {code}]") from exc


def _prepare_dlls():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel.SetDllDirectoryW(None):
        raise ctypes.WinError(ctypes.get_last_error())

    # Intel OpenMP in the Windows PyTorch wheel imports both system DLLs.
    # Resolve them from System32 before torch loads the rest of its libraries.
    system32 = 0x0800  # LOAD_LIBRARY_SEARCH_SYSTEM32
    handles = [_load(name, system32) for name in ("wintrust.dll", "imagehlp.dll")]
    handles.append(os.add_dll_directory(os.path.join(sys.prefix, "Scripts")))
    # The uv environment supplies the VC runtime even on a clean machine.
    for name in ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
        handles.append(_load(name, 0x1000))  # LOAD_LIBRARY_SEARCH_DEFAULT_DIRS
    handles.append(_load("ucrtbase.dll", system32))
    # Some torch builds use a different OpenMP runtime. Never search PATH
    # for a substitute if this wheel doesn't ship Intel OpenMP.
    openmp = os.path.join(sysconfig.get_path("platlib"), "torch", "lib", "libiomp5md.dll")
    if os.path.isfile(openmp):
        handles.append(_load(openmp, 0x1100))  # Also search this DLL's own directory.
    return handles


if sys.platform == "win32" and __name__ in {"__main__", "sitecustomize"}:
    _handles = _prepare_dlls()

if __name__ == "__main__":
    # TotalSegmentator starts separate CLI processes for inference. Loaded
    # libraries and AddDllDirectory handles belong to the current process.
    directory = os.path.dirname(os.path.abspath(__file__))
    inherited = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = directory + os.pathsep + inherited if inherited else directory
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    from totalsegmentator_mcp.mcp_server import main

    main()
