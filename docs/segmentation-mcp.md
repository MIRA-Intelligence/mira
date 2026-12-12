# TotalSegmentator in Mira

Open **MCP Servers**, find **TotalSegmentator**, and choose **Install**. Mira uses the official local stdio server. If the engine can find an installed `totalseg_mcp`, it runs that executable. Otherwise it uses `uv` to launch the published `TotalSegmentator[mcp]==2.18.0` package with Python 3.11 in an isolated environment. The first connection downloads Python dependencies. The first inference for a task may download its model weights. Input and output paths belong to the machine running the server.

In **Run MCP tool**, use `list_all_tasks` or `get_task_details` to explore the supported tasks. For a segmentation, choose `run_segmentation`, enter the image path and output directory, and set the task, device and speed. The optional `roi_subset` accepts class names. The server runs the job during the call and returns its report on completion. Mira gives the call up to one hour. The same tools are available to the agent after installation.

Private conversations use Mira's outbound approval for calls to this local stdio server, which can access the network. A manual run from the MCP settings page executes on the engine host.

See the [official MCP tool reference](https://github.com/wasserth/TotalSegmentator/blob/v2.18.0/totalsegmentator_mcp/README.md) for the full list of tools and the Streamable HTTP configuration.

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
