# Agent execution and verified handoffs

[Milestone 16](https://github.com/MIRA-Intelligence/mira/milestone/16) tracks the runtime changes.

## How the default profile works

New conversations start in **Auto**. The first user task triggers one short,
tool-free request to the conversation model before the agent loads instructions.
The request contains the first 4,096 characters of the task and a catalog of IDs
and descriptions. The model chooses a listed profile. This extra call can use
credits. A timeout (10 seconds), provider failure or invalid choice selects
Normal. The agent stores the decision in the session before starting the task.

* **Normal** covers general requests and loads `AGENTS.md`.
* **Research** covers study design, literature and evidence analysis.
* **Engineer** is for a delegated engineering goal with an observable end state
  that calls for implementation, verification and iteration. Routine actions
  such as installing software or running a test stay in **Normal**. Auto accepts
  Engineer only if the same selection response quotes the requested outcome
  from the first message. The engine discards the quote after checking it.
  A manual Engineer choice requires no classification.
* Custom profiles with a description are eligible. Their instructions stay out
  of the selector request. Descriptions are required on save. Older profiles
  without one remain available for manual use.
* **Team** requires a manual choice because it activates multiple roles.

Follow-ups, changes of topic, compaction and reloads retain the choice.
A manual pin takes precedence. Re-enabling Auto restores the session decision,
or Normal in a conversation that started manually. Existing chats without a
decision keep Normal in Auto. A new session or `/new` starts fresh. A native
scientific module or interactive plan uses Research in Auto without changing
the chat decision. No selection grants permissions or changes execution mode.

The profiles API reports `auto_profile_scope`, eligible IDs in `auto_profiles`,
and `builtin_descriptions`. The selector remains `auto` on the wire. Responses
include `effective_agent_profile`, and history includes the saved `auto_profile`.
The selector prompt and response are not added to conversation history.

## Live status

A foreground UI turn reports selection, model requests, retry waits, tool starts
and the arrival of non-visible model fragments. Counts are sampled at most once
every two seconds during continuous streaming. The live frames contain no model
text, command arguments or tool output. They do not enter chat history.
After 15 seconds without an update the UI shows how long output has been quiet.
A heartbeat alone does not clear this notice. The turn may still be running.

## What happens during a turn

`BaseAgentLoop` and `AgentRunner` each create a fresh `GuardEngine` per invocation.
They still own their respective transport and streaming logic. No mutable guard
state lives on the shared runner, registry or provider. A new turn has a fresh
iteration budget; a workflow checkpoint, not the repeat counter, crosses turns.

* A step is a model iteration, not an HTTP retry or an individual tool. One
  response can have several calls. A refused call still gets a tool result.
* After two consecutive matching tool names, canonical arguments and full
  result digests, the next request carries a warning. Attempt three is blocked
  before execution; attempt four stops this run. Interactive calls, delegation
  and waiting have separate semantics. Web lookup limits are per query/URL.
* Foreground `exec` timeouts come from the host, never from matching output
  text. Even when arguments change, the model gets recovery advice on the
  first timeout, a count on the second, and after three timeouts without a
  successful tool result, foreground execution pauses for the remainder of
  this batch and the next model step. A successful diagnostic or stage change
  clears the pause. Other tools and permitted background work remain available.
  Commands are never automatically restarted. Exact repeats still use the
  stricter rule above.
* Ordinary Quick Chat delegation (`spawn` and `consult`) inherits the chat
  working directory without creating a project. Verified assignments still
  take their root from the workflow contract.
* After 6 successful lookups Mira asks the model to use existing evidence.
  After 10 it asks which missing fact would change the next action. These
  counts include file and web tools and recognized foreground shell
  inspections. Mixed commands, tests, builds, jobs and opaque shell scripts
  cannot establish a stalled window. The classifier never authorizes a call.
* At each 15-lookup checkpoint, a pause requires 12 consecutive recognized
  inspections with at most 3 distinct result digests or a repeating sequence
  of 2 to 4 call/result pairs seen three times. Further lookups pause for
  one model step. A successful write, a new stage or user steering resets
  the search counters. An opaque shell command invalidates the evidence
  window while retaining the counts for early reminders. Novel searches
  can continue within the usual budget.
* Three consecutive identical errors prompt a diagnosis. Reminders are
  transient provider input. Blocked attempts retain an explicit tool receipt.
  `agent.guard` records reason, action and step without arguments or file
  contents. The numeric checkpoints are Mira policies.
* Outside a guard refusal, authorized reads still execute. Two intact reads of the same complete text
  file, same version and same range can share one copy in the provider request.
  Reuse requires a visible anchor after context trimming; it never alters the
  actual tool return value. A changed file or potential mutation invalidates reuse.
* The budget manager gives reminders on long runs. The last iteration is
  reserved for a handoff (except ordinary one-shot invocations). Tool schemas
  remain stable. A typed worker can submit on its last step. A free-text
  budget handoff from a worker is not an `ok` delivery.
* ModuleRun controls and tool visibility still apply. A workflow cannot grant a
  read-only role write access, or expand the tools of a restricted parent.

## While a turn is running

`SessionGuard` admits one coordinator at a time per scoped session in the
engine process. This is independent of the step and delivery guards: a side
question cannot load a skill, claim a worker's receipt or complete the
workflow. Different chats and workers of the same coordinator still run
concurrently. This is not a cross-process or filesystem lock.

Quick Chat gives each message a fresh `turn_id`. While a task is running,
the composer sends one of three `busy_action` values. Selecting a mode has
no effect until the user sends, and the selection resets after each send.

* **Steer (调整)** is the default. `steer` delivers text once to the current
  coordinator at its next step. An active `wait_subagents` yields running
  statuses while workers continue. The same turn retains its step budget
  and completion checks.
* **Queue (排队)** uses `queue` to start a new turn after earlier work finishes.
  Commands, attachments and explicitly selected skills use this path. A paused
  workflow checkpoint blocks unrelated queued work. The queue lives in memory.
* **Interrupt (打断)** sends `interrupt` with the active `target_turn_id`.
  The engine reserves the next slot, stops that turn and drains its child
  jobs. The new question then starts a fresh turn in the same chat, ahead
  of previously queued work. Completed file changes remain in place.

Older clients can use `ask` for a tool-free question about a bounded snapshot
of stage, tool and child statuses. Plain text from clients without an explicit
action still defaults to `ask` while busy. Only the UI transcript gets this
side exchange.

`target_turn_id` binds a request to the intended writer. Stale requests
cannot affect a successor. Side replies use `_side_reply: true` and
`parent_turn_id`. A successful interrupt emits the old turn's finish and
the new turn's start. The separate Stop button only stops its target.
The session-wide `/stop` command still includes queued work.

Codex disconnects before the first response use the provider's standard
bounded retries. A protocol failure after response headers is not replayed,
including via the image-stripping fallback.

## Skill instructions across turns

A skill history entry records a load of instructions. An entry for
`segmentation` alone says nothing about whether the segmentation server ran.
The Engine keeps the transcript and tool results on disk. When preparing a
request for another task, it replaces earlier on-demand skill bodies with short
receipts in the model's copy. Always-on skills remain in the system prompt.

An explicit continuation such as “继续刚才的任务” can reuse skills from
the preceding task. An unfinished workflow can also retain the skill owning
its checkpoint. A queued task or interrupt starts without that inheritance.
Answers submitted through `ask_user` stay in the same running turn.

When consolidation or the history window removes an eligible instruction,
the Engine restores it through the same persisted tool-message pair used for
manual selection. The history shows one context restoration (`recent` on
the wire). Later turns reuse that pair while it remains in view. Restorations
are limited to 20,000 characters per skill and 40,000 in total, newest first.
After changing topics, select the skill again to explicitly restart it.

## Opt into a verified assignment

An ordinary skill requires no changes. A workflow can add this `harness.yaml`
beside its `SKILL.md`. Paths are relative to the resolved project root (or the
active chat workspace if there is no project). A schema filename is relative
to the skill directory, not the output directory.

```yaml
schema_version: 1
name: review
audit_log: reports/worker-events.jsonl
max_gate_retries: 2
stages:
  - id: selection
    coordinator_mode: delegate
    required_roles: [environment, scanner]
    markers: [reports/selection.json]
    assignments:
      - role: scanner
        budget:
          max_iterations: 40
          reserve_finalization: 3
        output:
          destination: reports/selection.json
          max_retries: 2
          schema:
            type: object
            required: [selected]
            properties:
              selected: {type: string, minLength: 1}
            additionalProperties: false
```

1. The coordinator calls `spawn(task=..., assignment="environment")` and
   `spawn(task=..., assignment="scanner")`. Both must be collected. Environment
   needs a successful return; scanner needs a verified delivery. The assignment
   is independent of the optional Team `role`, labels and prompt text. An
   uncollected job must be collected before retrying the same slot.
2. Only the scanner gets `submit_result(result={"selected": "Birch"})`. Its
   iteration limit is capped by the parent's configured limit. The reserved
   steps only allow submission, not further exploration. Schema mismatches and
   text-only finishes consume correction attempts, never extend the step budget.
3. The host validates the JSON object (Draft 2020-12, local schema references
   only), writes atomically, and returns a receipt with `path`, `sha256` and
   `bytes`. Accepted submission ends the worker without another model call.
4. `wait_subagents` returns host task IDs, assignment, `status`, `stop_reason`,
   iterations, attempted tools and any delivery receipt. Only a matching,
   collected, intact delivery satisfies the assignment; a marker or textual
   claim alone cannot. Inspect `stop_reason` before scheduling a retry.
5. On a subsequent turn, the host rechecks saved receipts against disk. A
   missing or modified file reopens its assignment. Background processes do
   not survive engine restarts. Collect outstanding IDs and reassign lost work.

While a UI turn is in `wait_subagents`, `_activity_ping` frames carry
`_subagent_wait`: elapsed and timeout seconds plus the selected jobs' short
labels, IDs, statuses, step numbers and activity (starting, waiting for the
model, running tools or retrying). They refresh at the start, on partial
completion and model retry, and every ten seconds. An explicit `null` clears
the display at exit. These frames never enter chat history or the model's
messages. A heartbeat only confirms the wait is alive, not that a child is
making progress. The coordinator waits for all selected jobs or the original
deadline; a timeout still leaves unfinished jobs running.

The stage author chooses the policy. Without `assignments`, `required_roles`
keeps the legacy delegation, budget and marker rules, including free-form
`spawn` and repeated workers for the same role. In a stage with `assignments`,
the allowed IDs are the union of both lists. A contract upgrades the matching
role, never an optional alternative. Failure, a different task ID, and a
timeout do not count. A retry supersedes the previous outcome for that job.

For repeated verified jobs, let an earlier helper write a project-relative
manifest **only after validation**, e.g. `[{"module":"search","revision":"r2"}]`.
Use the manifest as the previous stage's marker. The next stage can declare:

```yaml
assignments:
  - role: reviewer
    for_each: {manifest: .pipeline/reviews.json, key: module, bind: [revision]}
    output:
      destination: reports/review-{item}.json
      schema:
        type: object
        properties:
          module: {type: string}
          revision: {type: string}
          evidence: {type: string, minLength: 1}
        required: [evidence]
```

The coordinator sees `reviewer:search`, never a bare `reviewer`. The host
binds `module` and `revision` as required constants and writes only
`reports/review-search.json`. Invalid, missing, empty or ambiguous task lists
block dispatch until repaired. A changed revision invalidates the old result.
The manifest is a routing input, not proof; recheck it against the authoritative
workflow records in the domain gate.

An assignment validates structure and recorded bytes, not scientific correctness.
Use the workflow's `completion_gate` for domain-specific validation. A failed
gate after its retry allowance produces a checkpoint, not a success. A question
or an explicit blocked report can end the conversation turn without completing
the workflow.

## Verification

Run `pytest tests/agent/test_guard_engine.py tests/agent/test_assignment_contract.py
tests/agent/test_guard_context.py` in the engine environment. In the companion
`mira-qa` checkout point `MIRA_ENGINE_DIR` to this checkout and `MIRA_ENGINE_PYTHON`
to its interpreter. `npm run qa:governance` tests the real gateway with a local
scripted model. `npm run qa:real -- --tags governance` runs those cases in
Electron. `npm run qa:live -- --case live-governance-selection` requires a
configured model and makes billable calls on synthetic data.
