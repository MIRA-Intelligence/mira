# Account voice input

`SpeechHttpApi` relays PCM and normalized ASR events between the authenticated UI and pinned account Gateway. It uses the existing device token and connects directly to Mira services, independently of model, web and environment proxies. Microphone input is never added to Agent messages until the user sends the resulting text. Neither audio nor transcriptions are written by the relay.

Each request is bound to `session_id` and `scope=chat|project`. Account/host policy, known project resolution, persistent private marks and outbound restrictions are checked server-side, including during audio upload. Shared Mira Server engines are rejected by existing account policy. Host network and outbound restrictions remain enforced before opening the direct connection.

Gateway requirements and rollout are documented in mira-account `docs/voice-input.md`. Real-provider microphone tests are required before production enablement. This worktree is on `feat/voice-input` and does not modify the user's original checkout.
