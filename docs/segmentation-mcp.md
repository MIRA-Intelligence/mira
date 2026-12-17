# TotalSegmentator in Mira

Open **MCP Servers**, find **TotalSegmentator**, and choose **Install and test**. Mira runs an existing `totalseg_mcp --transport stdio` if available. Otherwise, the first connection uses `uv tool run` to install [TotalSegmentator 2.18.0](https://pypi.org/project/TotalSegmentator/2.18.0/) and MCP SDK 2 in an isolated environment. uv reuses a compatible Python 3.11 or 3.12 when available and downloads a managed interpreter when needed. Windows uses x86-64 Python for compatibility with the imaging wheels. No system Python installation or manual PATH changes are required.

**Test connection** shows elapsed time and a scrolling log. When uv reports downloads, the log shows the interpreter or package name and the total size of that download. A cached start can skip those steps. The initial wait is 15 minutes. Once uv reports a download, the interactive test allows up to one hour in total. Choose **Cancel test** to stop it without removing the server configuration. The test finishes when the server returns its tool list. It does not download segmentation weights. If an engine administrator has disabled Python downloads or enabled offline mode, those settings still apply.

The **PyPI index / mirror** field defaults to `https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple` for new installations. Focus the empty field and press **Tab** to fill in the address, or type your own index. To use the engine's index settings instead, clear the filled address and click **Install and test**.

The **Python download mirror** field controls the interpreter download. Use a trusted uv-compatible `python-build-standalone` release root (the parent directory of the dated releases). The engine respects `UV_PYTHON_INSTALL_MIRROR` when this field is blank. An offline engine needs the interpreter and packages available in advance.

To install the tool ahead of time on the engine host, run the following commands before adding the catalog entry.

```sh
uv tool install --python '>=3.11,<3.13' --with 'mcp>=2,<3' 'TotalSegmentator[mcp]==2.18.0'
totalseg_mcp --help
```

On Windows, use `--python 'cpython->=3.11,<3.13-windows-x86_64-none'` in the optional installation command to match Mira's x86-64 selection.

When the Windows bundle launches the default catalog command, uv also installs `msvc-runtime>=14.44,<15` in the tool environment. The launcher passes the Windows directory to the tool, resets the DLL search directory, and loads the system and VC runtime dependencies before PyTorch's OpenMP library. The segmentation CLI starts a fresh Python process. A bundled `sitecustomize.py` applies the same setup in those workers. The launcher sets `PYTHONPATH` only for the tool's children. The engine, other MCP servers and system settings are unchanged.

If the test reports `WinError 126` after installing packages, check the named DLL and its dependencies. For example, Windows can report `libiomp5md.dll` even when that file is present in PyTorch. A Windows service can have its own uv cache and run under a different account from the user running PowerShell. Retest from Mira so the check uses the same account and Python environment. Model weights are not involved at this stage.

Choose **Test connection** and run `list_all_tasks` to check the connection without downloading model weights. Some tasks fetch missing weights from GitHub Releases on first inference. A PyPI mirror only supplies Python packages. If GitHub is blocked, copy the required extracted weights to the engine host and set **Local model weights folder** to the absolute path of the directory containing the model folders. Mira passes this as `TOTALSEG_WEIGHTS_PATH`. Leave it blank to use the default `~/.totalsegmentator/nnunet/results`. Input and output paths also refer to the engine host.

In **Run MCP tool**, use `list_all_tasks` or `get_task_details` to explore the supported tasks. For a segmentation, choose `run_segmentation`, enter the image path and output directory, and set the task, device and speed. The optional `roi_subset` accepts class names. The server runs the job during the call and returns its report on completion. Mira gives the call up to one hour. The same tools are available to the agent after installation.

Private conversations use Mira's outbound approval for calls to this local stdio server, which can access the network. A manual run from the MCP settings page executes on the engine host.

The server also provides `list_all_classes`, `get_class_options`, `get_modality`, `detect_contrast_phase` and `estimate_body_statistics`. For a separately managed Streamable HTTP server, run `totalseg_mcp --transport http --host 127.0.0.1 --port 8000` and connect to `http://127.0.0.1:8000/mcp` from the same host.

## Agent defaults

The built-in `segmentation` skill drives these tools. Its default project
preferences are GPU (one card, `CUDA_VISIBLE_DEVICES=0`), `fast`, statistics on,
and a multilabel file combined from the per-class masks after the run. On the
first segmentation in a project the agent asks once for the general parameters
and stores them in `.mira/segmentation/preferences.json`; later runs only
re-confirm the task and `roi_subset`.

The official MCP does not expose `multilabel`. The skill combines the
`<class>.nii.gz` masks into `segmentation_multilabel.nii.gz` with a small helper
script. `roi_subset` is a class filter, not a spatial ROI, and only applies to
`total*` tasks.
