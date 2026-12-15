# Chat attachments and MCP bundle review

Quick Chat (including Team) can show a card for a local file explicitly sent
by the existing `message(content=..., media=[...])` tool. The feature is
optional: set `MIRA_DELIVERY_CARDS=0` on the engine and restart to suppress
capture, hide cards in history, and refuse attachment-based review. Ordinary
messages and the MCP page's manual installation paths keep working.

## What is evidence?

* Prose, Markdown links, filenames, old tool traces and model-supplied
  assertions never create cards or prove a package was verified. There is no
  new model tool or required prompt syntax. Old sessions without file records
  are not rescanned.
* The engine snapshots explicit local files under the sending conversation's
  work directory. It skips missing, hidden, linked or out-of-scope files and
  limits the work to 16 paths, 2 GiB per file and a five-second wait. A failed
  probe must not fail the message. Recognizing a candidate uses a bounded
  read of ZIP members (a `mira-mcp.json` entry or a Python server entry);
  no extraction, import, execution or installation occurs during display.
* Cards travel in `metadata.attachments` on the response and the UI history
  event. The file ID, relative path and SHA-256 refer to that specific
  delivery. The engine never searches the conversation text for paths.
* An MCP candidate is **unverified** by default. With a declarative
  `completion_gate`, it is **pending** until the sending turn ends. Only a
  passing host gate AND the exact project-relative path and SHA-256 in the
  declared `state_file`'s `completion.files` map qualify for the shortcut.
  A failed gate is distinct from missing evidence or a blocked turn. The
  latest 128 recorded checks are retained per session; missing evidence
  always falls back to unverified. Private deliveries cannot authorize a
  global installation. Workflow verification is not an endorsement of the
  package's code, dependencies or scientific claims.

## Inspecting and installing

`GET /api/sessions/{session_id}/attachments/{id}` resolves an assistant
attachment from the session log and checks the current bytes. `?download=1`
streams the checked file; `?contents=1` lists up to 50 bundle member names.
Changed and missing files cannot be downloaded through the old card.

Review is an explicit action. `POST /api/mcp/bundles` accepts
`{"attachment":{"session_id":"chat-…","id":"…"}}` as an alternative to
manual upload or path. The engine checks policy, ownership and digest, stages
a copy and returns the normal install plan. A separate user confirmation
starts the normal install job. It rechecks the original, rebuilds the staged
tree from pinned bytes and refuses conflicting names, consumed or expired
tokens. A renderer reload can follow a recent job on the same engine without
submitting a new install. The MCP page remains authoritative after an engine
restart. A successful registration and a successful connection test are
different results.

## Regression checks

Run `pytest tests/test_delivery_cards.py tests/mcp_hub/test_mcp_bundle.py`
and the UI's `DeliveryCards` and `McpPage` suites. With paired worktrees, the
`mira-qa` commands `npm run qa:delivery-cards` and
`npm run qa:real -- --tags delivery-cards` use isolated homes, an offline
model script and a dependency-free stdio fixture, including install, call,
uninstall and a same-size ZIP replacement after review.
