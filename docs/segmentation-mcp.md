# TotalSegmentator in Mira

Open **MCP Servers**, find **TotalSegmentator**, and choose **Install**. Mira runs an existing `totalseg_mcp --transport stdio` if available. Otherwise, the first connection uses `uv tool run` to install [TotalSegmentator 2.18.0](https://pypi.org/project/TotalSegmentator/2.18.0/) and MCP SDK 2 in an isolated environment. The engine host needs a local Python 3.11 or 3.12. Mira disables automatic Python downloads so installation does not need GitHub. You can use the **PyPI index / mirror** field to select a package index such as `https://pypi.tuna.tsinghua.edu.cn/simple`.

To install the tool ahead of time on the engine host, run the following commands before adding the catalog entry.

```sh
uv tool install --no-python-downloads --python '>=3.11,<3.13' --with 'mcp>=2,<3' 'TotalSegmentator[mcp]==2.18.0'
totalseg_mcp --help
```

Choose **Test** and run `list_all_tasks` to check the connection without downloading model weights. Some tasks fetch missing weights from GitHub Releases on first inference. A PyPI mirror only supplies Python packages. If GitHub is blocked, copy the required extracted weights to the engine host and set **Local model weights folder** to the absolute path of the directory containing the model folders. Mira passes this as `TOTALSEG_WEIGHTS_PATH`. Leave it blank to use the default `~/.totalsegmentator/nnunet/results`. Input and output paths also refer to the engine host.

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
