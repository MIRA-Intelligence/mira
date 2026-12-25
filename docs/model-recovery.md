# Model request recovery

On a transient connection error, timeout, temporary rate limit or service error, the
standard provider policy retries the current generation five times. The default
waits are 2, 5, 10, 20 and 30 seconds. A provider retry hint takes precedence.
Each configured fallback candidate has its own retry budget. Authentication
failures, exhausted quotas and explicit no-replay decisions do not enter the
interactive recovery loop.

The OpenAI-compatible path (including DeepSeek and Custom) uses the following
environment variables, in seconds.

| Variable | Default | Scope |
| --- | ---: | --- |
| MIRA_LLM_CONNECT_TIMEOUT_S | 30 | Connect and pool acquisition |
| MIRA_LLM_READ_TIMEOUT_S | 120 | HTTP read/write and stream startup including the first event |
| MIRA_STREAM_IDLE_TIMEOUT_S | 90 | Waiting for stream progress after headers arrive |

For streaming chat, the earlier deadline applies while waiting for the first
event. Text, reasoning and tool argument deltas refresh the idle deadline.
A Chat Completions stream needs a finish reason, and a Responses stream needs a
terminal event. An unexpected end discards the incomplete generation. Custom
gateways that omit the finish reason need to send it in the final choice.

The desktop client opts in with both `turn_events=1` and `model_recovery=1` on
the WebSocket. During backoff the user can retry immediately or stop. When
retries and eligible fallback routes are exhausted, the live turn waits for
resume, model selection or stop. Model selection is limited to route candidates
and saved models on the failed provider, and applies to this agent loop only.
The Engine retains the current request and earlier tool results in memory.
This avoids automatically executing earlier steps again. It cannot guarantee
that a model will never request the same operation in a later generation.

The UI restores pending controls from the active turns endpoint after reconnect.
Each control is bound to its session, turn and a unique wait ID. Closing or
restarting the Engine ends the in-memory pause. A paused turn holds its session
and defers runtime replacement until the turn ends. Older clients and background
workers receive a final error instead of waiting for a recovery control.
