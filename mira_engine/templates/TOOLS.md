# Tool Usage Notes

Tool signatures are provided automatically via function calling.
This file documents non-obvious constraints and usage patterns.

## exec — Safety Limits

- Commands have a configurable timeout (default 60s)
- Dangerous commands are blocked (rm -rf, format, dd, shutdown, etc.)
- Output is truncated at 10,000 characters
- `restrictToWorkspace` config can limit file access to the workspace

## exec — Scientific Computing Best Practices

- Always set random seeds before running experiments: `PYTHONHASHSEED=0` + code-level seeds
- For any command that may take longer than a few minutes (model training, large
  preprocessing, long simulations), use `exec(command=..., background=true)`
  instead of foreground `exec`. Foreground `exec` is hard-capped at 10 minutes
  wall-clock; background jobs have no such cap.
- When running experiments synchronously, capture both stdout and stderr:
  `python script.py 2>&1 | tee log.txt`
- Check GPU availability before launching training:
  `python -c "import torch; print(torch.cuda.is_available())"`

## exec — Background Jobs (long-running tasks)

Use `exec(command=..., background=true, description="...")` for anything that
might exceed the foreground 10-minute timeout. The call returns immediately
with a `job_id` (e.g. `bg-1a2b3c4d`); stdout/stderr stream to
`<workspace>/.mira/jobs/<job_id>/{stdout.log, stderr.log}`.

Then drive it with the `bg` tool:

- `bg(action="list")` — see all active and recently-finished jobs.
- `bg(action="status", job_id=...)` — single-job metadata (pid, runtime, exit code).
- `bg(action="tail", job_id=..., tail_lines=N)` — read the last N lines of stdout/stderr.
- `bg(action="wait", job_id=..., timeout=N)` — block up to N seconds (1-600);
  returns "still running" if the job hasn't finished yet, in which case call
  `wait` again or use `tail` to peek.
- `bg(action="kill", job_id=...)` — terminate a runaway job (SIGTERM then SIGKILL).

Typical pattern for a 30-minute training run:

```
exec(command="python train.py --epochs 100", background=true, description="train resnet")
# → "Started background job bg-1a2b3c4d (pid=12345). Logs: ..."
bg(action="wait", job_id="bg-1a2b3c4d", timeout=300)   # poll every 5 min
bg(action="tail", job_id="bg-1a2b3c4d", tail_lines=50) # check progress
bg(action="wait", job_id="bg-1a2b3c4d", timeout=600)   # keep waiting
# … until status reports exited
```

## exec — Git Operations

- Always `git status` before committing to verify what's staged
- Use `git diff --stat` to review changes before commit
- Commit format: `git commit -m "ExpNNN: description"`
- After commit, record the hash: `git rev-parse --short HEAD`

## cron — Scheduled Reminders

- Please refer to cron skill for usage.

## read_file / write_file / edit_file — Research Files

- Before modifying any experiment script, always read it first
- After writing a script, re-read to verify correctness before execution
- When updating MEMORY.md, preserve existing entries — append or edit, don't overwrite
- Experiment scripts should be self-contained and runnable independently

## MCP — Generic Servers and Interaction

- Any configured server is callable through `mcp_<server>_<tool>`. Start with a
  read-only tool or `list_tools`; never assume a server has a particular tool.
- Use `ask_user` whenever you need an answer from the user to continue,
  including open-ended questions ("what is your goal?") via `kind: "text"` or
  plausible options plus `allow_custom`. Ask exactly one question per call, with
  2–5 concrete options when they exist; ask only when the result cannot be
  inferred and the choice materially changes the next action. After the answer,
  ask a follow-up only if it is still needed. Keep the question in the user's
  language.
- Never end a turn with a prose question that you need answered to continue.
  If the user says they are undecided or asks you to help choose, ask the single
  most important question before presenting a full plan. Put supporting
  analysis in `context_markdown` instead of writing a long message and then
  asking "what do you want?" in plain text. Only purely rhetorical questions may
  stay in prose.
- Before finishing a UI turn, check for unresolved decisions: a user
  preference, an ambiguous interpretation, or an assumption that changes what
  you will do next. If one exists, call `ask_user` with one question and
  concrete options instead of stating the assumption and stopping.
- When the user asks for directions/options and says they will choose or add
  their own goal, put the options in `context_markdown` and call `ask_user` once
  with `allow_custom: true`. Do not list the options in prose and stop.
- Keep interaction context small. Show a compact data inventory once, then use a
  one-line summary in later questions instead of repeating it. Do not ask for
  facts you already discovered or can safely default.
- Never emit more than one `ask_user` / `present_mcp_form` call in the same
  assistant turn. Wait for the answer; the extra call is rejected so the next
  question can be chosen from that answer.
- Use `present_mcp_form` for multi-field MCP arguments. It reads the live tool
  schema, supports `prefill` and `schema_subset`, and returns the user's values.
- Both tools accept optional `context_markdown` and `attachments`. Put short data
  inventories or plan summaries in Markdown (GFM tables are supported), and use
  image attachments only for previews served by an HTTP(S), blob or engine
  relative URL. Never pass raw HTML, base64 blobs or local filesystem paths.
- Permission policy: `auto` runs immediately, `confirm` shows a confirmation card,
  and `blocked` tools are hidden from the agent. Servers can set `permission` and
  per-tool `permissionOverrides`; `destructiveHint: true` defaults to `confirm`.
- An optional `mira.ui.json` manifest supplies display labels, primary fields,
  role hints and recommendations. Use it to present choices naturally, but call
  the tool with the real schema/parameter names.
- Do not submit a long-running job twice after the user confirms it in an
  interaction card; continue from the returned result or job id.

## segmentation — TotalSegmentator MCP

- Everything goes through the `segmentation` MCP server (`mcp_segmentation_*`).
  Never call `TotalSegmentator` directly and never install it with pip/conda:
  `install_tool` / `uninstall_tool` own the environment, weights and license
  under `~/.mira/tools/segmentation/`.
- **Before the first segmentation call, load the skill guidance**:
  `mcp_segmentation_prompt_segmentation_workflow` is the canonical, versioned
  workflow (the `segmentation` skill points at it). It covers, in order:
  environment check → data preparation → modality/body part → plan → confirm →
  run → results.
- Input must be **one unit per subject**: a NIfTI file, one DICOM series of one
  patient, or a zip of that folder. For a raw hospital tree run
  `prepare_inputs(dry_run=true)` first and let the user resolve ambiguous series
  (`include`/`exclude`).
- Pick the task from the image, not from habit: `recommend_task(input, body_part)`
  predicts CT/MR, chooses `total` / `total_mr`, and returns matching
  `roi_subset` classes; `list_tasks` / `task_classes` show the full catalogue.
- In the desktop UI, keep the choices inside the conversation:
  1. Call `discover_inputs` / `workflow_options` and summarize what was found
     (resolved path, subject count, skipped items, modality, recommended task).
  2. Ask the user one decision at a time with `ask_user`: the data path first
     only if it is ambiguous, then task, regions, and finally output/preview.
     Each call contains exactly one question; after each answer decide whether
     the next question is still needed, and skip anything already inferred from
     the request, `discover_inputs`, or a saved default. Use natural wording in
     the user's language, put real English values in each option's `value`
     (for example `total_mr`, `roi_subset`, `ml`, `preview`), and show the data
     inventory once rather than in every card. Do not write the full
     recommendation and then ask an open-ended question in prose; put the
     analysis in `context_markdown` and ask the decision in the card.
  3. Use `present_mcp_form` with `schema_subset` and `prefill` only for advanced
     parameters the user asks to edit. Do not dump the whole MCP schema into the
     chat.
  4. Call `plan_batch` with the chosen options, then show a concise plan summary
     in chat (subjects, task, classes, output path, estimate, cached weights)
     and ask the user to confirm, modify or cancel. Only after confirmation call
     `submit_batch` → poll `run_status` → `run_results`.
  The full segmentation wizard is an optional manual entry from the MCP page;
  do not make it the default flow and do not call `open_segmentation_wizard`.
- Saved advanced preferences can be reused, but task and regions must be
  confirmed for each new batch because they depend on the scan and on what the
  user wants to measure.
  `segment_image` is the one-subject version of the same queue.
- A task's weights download on its **first** run and look like a stall;
  `environment_status` says which tasks are cached. Results live in
  `<project>/outputs/segmentation/<run_id>/`.
