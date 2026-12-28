# Model request recovery

## Slow responses

Mira times each model request independently. For a streaming request, it waits
up to 120 seconds for the first meaningful event before showing a waiting
status. After the first event, 90 seconds without progress triggers the same
status. For a non-streaming request the first response is the complete reply.

The waiting status keeps the original request open. The desktop shows the
elapsed time for the entire turn and offers **Retry now** alongside the usual
stop control. If output arrives, the waiting status clears automatically.
Retry now cancels the local attempt and requests a new generation with the
same inputs. It does not use an automatic retry. A provider may still finish
or bill a request after local cancellation.

The default hard limit is 600 seconds for either wait. Text, reasoning and
tool argument deltas start a new idle interval. Headers, queue notifications,
empty frames and pings do not reset the clocks. A stream that keeps making
progress has no total duration limit here. Tool execution, including package
installation, has its own timeouts. A network error or interrupted stream can
trigger recovery immediately, even before either waiting status appears.
Provider and proxy limits can end a request earlier.

## Configuration

All values are in seconds. In `config.json`, add optional fields under the
relevant provider's `timeouts` object. Each field overrides its environment
variable for that provider. Unspecified fields inherit the environment value
or the default below. No configuration change is needed to use the defaults.

| Provider field | Environment variable | Default | Scope |
| --- | --- | ---: | --- |
| `connect` | `MIRA_LLM_CONNECT_TIMEOUT_S` | 30 | HTTP connection and pool acquisition |
| `firstResponseSoft` | `MIRA_LLM_FIRST_SOFT_TIMEOUT_S` | 120 | Show the initial waiting status |
| `firstResponseHard` | `MIRA_LLM_READ_TIMEOUT_S` | 600 | First meaningful response, including startup |
| `streamIdleSoft` | `MIRA_STREAM_IDLE_SOFT_TIMEOUT_S` | 90 | Show the waiting status during a stream |
| `streamIdleHard` | `MIRA_STREAM_IDLE_TIMEOUT_S` | 600 | Maximum gap in stream progress |

For example, to allow 15 minutes for a slower DeepSeek model to start, merge
the following fields into the existing provider entry. Keep its other settings.

```json
{
  "providers": {
    "deepseek": {
      "timeouts": {
        "firstResponseHard": 900
      }
    }
  }
}
```

Use positive numbers. When setting both thresholds for a phase, set the soft
value below the hard value. If an inherited setting leaves no time for a
notice before the hard limit, Mira skips the notice. Existing read and idle
environment overrides remain hard limits. NVIDIA also honors the existing
`MIRA_NVIDIA_TIMEOUT_S` override for the first response.

## Interruptions and retries

On a transient connection error, timeout, temporary rate limit or service error,
the standard provider policy retries the current generation up to five times.
The default waits are 2, 5, 10, 20 and 30 seconds. A provider retry hint takes
precedence. Each configured fallback candidate has its own retry budget.
Authentication failures, exhausted quotas and explicit no-replay decisions do
not enter the interactive recovery loop.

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
