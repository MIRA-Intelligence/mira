# Mira's data boundary: compliance document

For hospital IT, data-security and compliance teams. The one-page explanation for doctors is [doctors.en.md](doctors.en.md).

This describes what the current version actually does. Capabilities that are not available yet are listed separately in section 8 and are not described as present anywhere else.

## 1. Components and deployment

| Component | Runs on | Role |
|---|---|---|
| Mira desktop | The doctor's computer (Electron) | User interface. Talks only to the engine on this computer or on the configured server. |
| Mira engine | The doctor's computer, or one process per user on Mira Server | Runs the agent, calls models, runs tools. Data lives in `MIRA_HOME` (default `~/.mira`). |
| Mira Server (optional) | A Linux server inside the hospital | Multi-user sign-in. Starts each user's engine. Proxies requests to team model providers and counts usage. |

## 2. Data flow

```mermaid
flowchart LR
  subgraph PC[Doctor's computer / user session on Mira Server]
    UI[Desktop] <--> E[Engine]
    E --- M[(MIRA_HOME<br/>conversations, long-term memory, private data, send log)]
    E --> SB[Command sandbox<br/>bwrap on Linux, Seatbelt on macOS]
  end
  E -->|conversation context| LLM[Model provider chosen by the user]
  E -.->|team providers| S[Mira Server /llm proxy] -->|team key| LLM
  E -->|search terms / URLs| WEB[Search engines, web pages, PubMed, Skill Hub, MCP]
  UI -.->|only when the user submits feedback| FB[Developers' feedback channel]
  UI -.->|version check, can be turned off| GH[GitHub Releases]
```

- **What a model provider receives:** the system prompt (Mira's instructions and long-term memory), the conversation history, file excerpts the agent read, and tool output.
- **Files are never uploaded whole.** Only content the agent actually reads enters a request.
- **Mira does no automatic de-identification or pseudonymization.** For now, users are expected to remove identifying information before sending.

## 3. Every outbound path and its control

| Path | Destination | What is sent | Control |
|---|---|---|---|
| Model requests | The chosen provider, or the Mira Server proxy | Conversation context | Each request is written to the send log, and the data-terms badge shows the provider's terms. Team providers go through the server proxy: the real key stays on the server, and the server counts tokens without recording content. |
| Background memory consolidation (Dream) | Same | Recent normal conversations and the long-term memory files | Runs about every 2 hours, and only when there is new history. Private conversations are excluded. Written to the send log. |
| Heartbeat | Same | The content of `HEARTBEAT.md` | Runs only if the user created that file. `gateway.heartbeat.enabled` turns it off. |
| Web search / fetch | The configured search service (DuckDuckGo by default), any web page | Search terms, URLs | Outbound gate (section 4). In private sessions, redirects to another site are refused. |
| PubMed | eutils.ncbi.nlm.nih.gov | Search terms | Outbound gate |
| Skill Hub | hub.mira-intelligence.com | No user content (downloads the index and Skill packages) | Outbound gate. Host policy `plugin_install = false` disables it. |
| MCP servers | Servers the user configured: local ones run on this computer, remote ones (HTTP/SSE) are third-party services on the internet | Tool arguments | Outbound gate; a remote server is shown and logged by its URL, and the MCP page labels it "Remote · third party". In a private session a server installed from a bundle (MCP page → Install bundle) runs as a separate copy in the command sandbox with the network off: it reads its own folder and reads and writes only the session's folder, so those calls need no confirmation. Other servers are confirmed on every call, or refused in strict mode. Where no sandbox works (Windows), bundle servers are confirmed too. |
| Messages to outside channels | DingTalk, Feishu, WeChat, etc. (all off by default) | Message text, attachments | Outbound gate. A private session's messages go only to the Mira window. |
| Running commands | Whatever the command contacts | Unknown | Private sessions: commands always run in a sandbox with the network off (bwrap on Linux, Seatbelt on macOS). Normal sessions: sandboxed only when the user turns the command sandbox on (Settings → Sandbox, or `/sandbox on` in the Mira window; `tools.exec.sandbox`) or the host policy sets it; with `sandboxNetwork = "proxy"` commands reach only allowlisted hosts (never model providers), and each connection is written to the send log. When a command fails because of the sandbox, the user is asked in Mira whether to run it once outside it: always for a private session's sandbox, and for a sandbox the user turned on unless `tools.exec.sandboxAskOutside` is off. Strict mode, unattended turns and other channels refuse without asking, a sandbox the host policy sets is never left, and every answer is written to the send log. Windows: each command in a private session needs confirmation. Users edit their allowlist and the sandbox network in Settings → Sandbox; the research preset, the administrator's hosts and the always-refused model provider hosts are shown there read-only. |
| Version check | api.github.com | IP address, version number | Desktop: Settings → App Updates → "Check for updates automatically" turns it off; manual checks still work. |
| User feedback | The developers' feedback channel | The feedback text, optional contact, an anonymous client handle, version, OS, page, locale | Sent only when the user clicks Submit. Failed reports are never resent on their own: the user resends or discards them in Settings. TLS certificates are always verified. |
| Model list / connection test | The provider being configured | The API key | Only when the user clicks |

**Mira has no telemetry, analytics, crash upload or other "phone home".** Section 7 has the full inventory.

## 4. Private sessions and the outbound gate

- **Marking a session private:** the user can mark a conversation or project private (🔒). The engine records the mark in `MIRA_HOME/private/marks.json`. A mark can be added but never removed, and agents cannot change it.
- **The outbound gate:** every tool call that could send data off the machine passes through one gate, which decides in this order:
  1. An attachment from long-term memory or the private data directory: refused in every session. No confirmation can allow it.
  2. A normal session: allowed and written to the send log.
  3. An unattended turn in a private session (scheduled job, heartbeat, background sub-agent): refused.
  4. A web fetch in a private session to an allowlisted host: allowed.
  5. Strict mode: refused. Otherwise the user is asked in the interface. No answer within the timeout (120 s by default) means refused.
- **Administrator controls:**
  - `[outbound]` in `/etc/mira/policy.toml` can force strict mode or set allowed hosts.
  - If the policy file cannot be read, private sessions behave as strict.
- **Other limits in a private session:**
  - It writes freely only inside its own folder: `MIRA_HOME/private/chats/<id>` for a chat, or the project folder.
  - Writing outside that folder needs the user's confirmation, once per file. In strict mode or an unattended turn it is refused.
  - It never writes engine state (`.mira`, scheduled jobs, the heartbeat file).
  - Replies and scheduled deliveries go only to the Mira window.

### The vault and the private compartment

- **The vault.** Folders of private files.
  - `MIRA_HOME/vault` is always one, and the user adds others in Settings → Vault. Only the user changes the list; host policy `[vault] allowed_roots` limits where vault folders may be.
  - Only the `vault` tool reads them. It can list, search, read (text is extracted from PDF and Word files) and copy. Every call is written to the send log, without the file's content. Extracted text is cached in `MIRA_HOME/private/index`.
  - The file tools (read, write, edit, list, grep, glob) refuse vault folders. Paths are compared after resolving symlinks, and without regard to case on macOS and Windows.
  - The command sandbox never sees the vault. A vault inside the workspace is masked, and a sandbox path that contains a vault is a configuration error. Without a sandbox, a command that names a vault path is refused; this is best effort.
- **Reading the vault makes a conversation private.**
  - The moment a normal conversation reads vault content, it becomes private. Outbound actions in the rest of that turn already need confirmation.
  - From then on the chat works in its private folder, and `vault.copy` copies only into a private folder.
- **A vault folder opened as a project.** This needs the user's explicit consent. That folder then becomes a read-write private project, open only to that project's own turns; the rest of the vault stays closed.
- **The private compartment** (`MIRA_HOME/private`, 0700).
  - `mind/` holds private conversations' history and the `MEMORY.md` that the private Dream builds from it. Private sessions read it in addition to the shared memory; normal sessions never do.
  - Nothing flows back from it to the shared memory, except one line at a time that the user moves in Settings → Private memory.
  - Private conversations' session logs are invisible to every agent's file tools and read as empty files in the sandbox.
- **`taint_mode` and the outbound mode.**
  - `taint_mode` is the outbound setting `tools.outbound.mode`: `confirm` (the default; every outbound action is confirmed) or `strict` (nothing is sent, and a private session cannot run commands without a sandbox).
  - On Mira Server, host policy `[outbound] mode = "strict"` locks it.
  - Where there is no command sandbox (Windows, or no working sandbox), the interface says that vault protection is incomplete on this platform.

## 5. Send log and audit export

- **Storage:** `MIRA_HOME/private/send-log/YYYY-MM-DD.jsonl` (files 0600, directory 0700).
- **Retention:** 30 days by default; `tools.outbound.sendLogRetentionDays` sets it (1–3650).
- **Access:** agent file tools cannot read this directory, and the command sandbox never mounts it.
- **One record** for every model request actually sent (each retry and fallback counts), and one for every outbound-gate decision.
- **What a record keeps:**
  - Private sessions keep the content actually sent. API keys and headers are never recorded, and inline images are replaced by their size and hash.
  - Normal sessions keep only the size and a SHA-256.

The "Send log" panel in the interface exports JSONL or CSV. API:

```
GET /api/sessions/{id}/send-log
GET /api/sessions/{id}/send-log/{record_id}
GET /api/send-log/export?format=jsonl|csv&from=YYYY-MM-DD&to=YYYY-MM-DD&session=<id>&project=<id>
```

| Field | Meaning |
|---|---|
| `id`, `time` | Record id, time with time zone |
| `kind` | `llm` (model request) or `tool` (outbound-gate decision) |
| `session`, `chat_id`, `channel`, `project` | The conversation and project |
| `sensitivity` | `normal` or `sensitive` (private) |
| `provider`, `model`, `endpoint` | Model provider, model, target host (`llm`) |
| `messages`, `characters`, `images`, `tools` | Number of messages, characters, images and tools in the request (`llm`) |
| `sha256` | Hash of the request content (`llm`) |
| `tool`, `outbound_kind`, `target`, `attachments`, `decision`, `reason`, `attended` | Tool, outbound kind, target, number of attachments, allowed or refused and why, whether someone was present (`tool`) |
| `payload` | Private sessions only: the content actually sent |

## 6. Provider terms and cross-border transfer

- **The badge:** the status-bar badge shows the data terms of the current primary model provider. The built-in terms summarize each provider's published API terms:

  | Provider | Built-in terms |
  |---|---|
  | Anthropic, OpenAI, Azure OpenAI | No training, kept 30 days by default |
  | Gemini, ChatGPT plans, GitHub Copilot | Depends on the plan |
  | Local or private-network addresses | Local |
  | Anything else | Unknown |

- **Overriding them:** the built-in terms are for reference; the hospital's agreement with the provider is what counts. Administrators can override them in the configuration with `providers.<name>.dataTerms` (`training`, `retentionDays`, `note`, `source`).
- **Cross-border transfer:**
  - Using a provider in another jurisdiction transfers data across borders. The hospital must assess this under the applicable law, for example the cross-border transfer rules of China's Personal Information Protection Law.
  - A domestic provider, or a model hosted inside the hospital (Ollama, vLLM, etc.; the badge shows "Local"), avoids the transfer.
- **OpenRouter:** Mira adds request headers that identify the application, not the user.

## 7. "Mira collects nothing": audit result

We reviewed every piece of networking code in the engine, Mira Server and the desktop app. The results:

- **No telemetry:** there is no telemetry, analytics, crash upload, advertising or analytics SDK. Crash reports stay on the machine (`uploadToServer: false`).
- **No hidden user data:** no call sends user content or identifiers without the user knowing.
- **Network use without a user action is limited to:**
  - the desktop version check (GitHub; can be turned off);
  - a one-time download of the tiktoken encoding file the first time tokens are estimated (no user content);
  - background memory consolidation and heartbeat, which go to the user's own chosen model provider (section 3);
  - on Linux, Chromium may download spell-check dictionaries.
- **Fixed:**
  - LiteLLM downloaded its model price table from GitHub at every start. It now uses the copy shipped with it.
  - Remote images in model replies loaded automatically, which prompt injection could use to carry data out in the URL. They are now shown as a link that opens only when clicked.
  - Failed feedback was resent automatically at every start, retrying with certificate checks turned off when verification failed. The user now decides whether to resend, and certificates are always verified.
- **Known remainder:** an agent-generated HTML file opened in the preview may load outside resources.

## 8. Threat model and residual risk

**Protected against:**
- an agent, under prompt injection, trying to carry data out;
- a user sending private content outside by mistake;
- the software itself reporting back without the user knowing.

**Out of scope or not available yet:**

- **Automatic de-identification / pseudonymization:** not available; users remove identifying information themselves.
- **Hospital mode / a single egress** (all traffic only through the hospital's server, enforced by the kernel): not available; being designed. Today the engine reaches user-configured providers, web search, Skill Hub and the like directly.
- **Command sandbox for normal sessions:** off by default. The user turns it on in Settings → Sandbox or with `/sandbox on` (which sets `tools.exec.sandbox` to `bwrap` on Linux or `seatbelt` on macOS); a host policy can require it. While it is off, commands the agent runs in a normal session can read local files, including the send log. `/sandbox` works only in the Mira window, never from another channel or an unattended turn.
- **Windows:** no command sandbox. In private sessions each command needs confirmation.
- **Server administrators:** root on Mira Server can read every user's data.
- **Model providers:** what happens after data is sent is governed by the provider's terms and agreements, which Mira cannot verify.
- **Normal sessions:** outbound actions are recorded, not stopped. Use a private session for content that needs control.
