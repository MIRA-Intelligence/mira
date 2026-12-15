# Mira's data boundary (for doctors)

This page answers four questions: what leaves your computer, what never does, where you can see what was sent, and what the limits are.

## 1. What may leave?

**Only what Mira has to send to a language model to answer you, and only to the model provider you chose.**

- Each time you ask something, Mira sends the conversation to the model you picked under "Model providers". That conversation includes your question, earlier answers, and the file contents and tool results Mira read to answer.
- The badge next to the model name in the status bar says how that provider treats data, for example "No training · kept 30 days", "Local · stays on your network" or "Terms unknown". An amber badge means the data may be used for training or the terms are unknown, so be careful with patient information.
- Web search, fetching a web page, PubMed searches and installing a Skill also use the network; what they send is the search terms or the address.

**Mira does not de-identify anything yet.** Before you send, remove names, ID numbers, record numbers, phone numbers and anything else that identifies a patient.

## 2. What never leaves?

- **Nothing goes to the company that makes Mira.**
  - Mira has no telemetry, analytics or crash reporting.
  - The only thing it does on its own is check for a new version, which sends just your IP address and the version number. You can turn this off in Settings → App Updates.
  - Feedback reaches the developers only when you click "Submit feedback" yourself.
- **Files are never uploaded whole.** Only the parts Mira actually reads to answer you enter the conversation sent to the model.
- **In a private conversation (🔒):**
  - Before anything uses the network (search, fetching a page, sending a message, calling an outside service), Mira asks you. If you say no, nothing is sent. Background work that nobody can confirm is refused.
  - Commands run in a sandbox without network (Linux and Mac). If a command fails because of the sandbox, Mira asks whether to run it outside the sandbox, where it can reach the network and every file; if you say no, it is not run. On computers without a sandbox (Windows), every command needs your confirmation.
  - Writing a file outside the private folder needs your confirmation, once per file.
  - Paper tools installed from a bundle on the MCP page run offline here, in the same sandbox, and only see this conversation's folder, so Mira does not ask. Remote MCP servers ("Remote · third party" on the MCP page) are run by someone else on the internet: never allow them to receive patient data.
  - Replies go only to the Mira window, never to WeChat, Feishu or other outside channels.
  - Private conversations go only into a separate "private memory" that normal conversations never read. Only you can move a line from it into the shared memory, in Settings → Private memory.
- **The vault** (Settings → Vault): only Mira's vault tool can read its files, and every read is recorded in the send log. File tools and commands cannot see them. A conversation that reads the vault becomes private automatically.
- **Mira's long-term memory** (your preferences and lasting notes) goes to your chosen model as background with each conversation. It is never sent anywhere else as an attachment and never appears inside the command sandbox. About every 2 hours, Mira sends recent normal conversations to your chosen model to update this memory; private conversations are left out.

## 3. Where can I see what was sent?

Click **"↗ Send log"** in the status bar:

- It lists every request this conversation sent to a model (to whom, which model, how many messages and characters) and every network tool call, sent or blocked.
- In a **private conversation** you can open the exact content that was sent, message by message. For normal conversations only the size and a fingerprint are kept, not the content.
- You can export it as JSONL or CSV for your IT or compliance team.
- The log stays on your computer (30 days by default), and Mira's agents cannot read it.

## 4. What are the limits?

- **No automatic de-identification**; see point 1.
- **A provider's promises are its own terms.** The badge summarizes published terms; your agreement with the provider is what counts. Your IT team can set the terms you actually signed in the configuration.
- **A provider outside your country** means data crosses borders. Whether that is allowed is your hospital's decision under the applicable law. You can use a domestic or locally hosted model instead.
- **On a team server (Mira Server)**, the server administrator (root) can technically see every user's data.
- **Commands in normal conversations are not sandboxed by default.** Commands the agent runs can read files on your computer. You can turn the sandbox on for normal conversations in Settings → Sandbox, or by typing `/sandbox on` in the chat; if it then stops a command, Mira asks whether to run it outside the sandbox. Windows has no sandbox, so in private conversations each command asks you first.
- **A "hospital mode"**, in which all traffic goes only through the hospital's server, is not available yet; it is being designed.

The data flow, threat model and audit format are described in the [compliance document](compliance.en.md).
