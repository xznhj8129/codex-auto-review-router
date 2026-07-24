# Codex Auto-Review Router

This standalone Python service keeps the main Codex model on ChatGPT while
routing the hidden `codex-auto-review` approval reviewer to a local
llama-server model.

Because codex-auto-review is **EATING MY GODDAMN TOKENS BECAUSE OF CONTEXT AMPLIFICATION!!! SAM ALTMAN! GIVE ME BACK MY USAGE!!**

It uses only the Python standard library.

## How It Routes

```text
Codex
  |
  +-- main model requests ----------> ChatGPT Codex backend
  |
  +-- model = codex-auto-review ----> local ternary-bonsai-27b
```

The router binds only to `127.0.0.1`. It removes ChatGPT credentials before
sending review requests to llama-server. Main-model requests retain their
authentication and are forwarded to ChatGPT.

## Prerequisites

- Python 3.8 or newer.
- Codex already signed in to ChatGPT.
- llama-server listening on `http://127.0.0.1:8080`.
- The local model exposed as `ternary-bonsai-27b`.

Verify llama-server before starting the router:

```bash
curl -fsS http://127.0.0.1:8080/v1/models
```

The response must contain:

```json
"id": "ternary-bonsai-27b"
```

If the URL or model ID differs, update `[local]` in `router.ini`.

## Start

From this directory, start the router in a dedicated terminal:

```bash
python3 router.py router.ini
```

The startup line should show:

```text
listen=http://127.0.0.1:8090 review_model=codex-auto-review local_model=ternary-bonsai-27b
```

Leave this process running while using Codex. Stop it with `Ctrl+C`.

Codex will be unable to reach either model backend while configured to use the
router but the router is stopped.

## Test

Run the local integration tests:

```bash
python3 -m unittest -v
```

All five tests must report `ok`. They verify:

- `codex-auto-review` is rewritten and routed locally.
- ChatGPT credentials are removed from local requests.
- JSON-schema and instruction compatibility translations are applied.
- Local reviews are serialized.
- Abandoned reviews close their llama-server connection.
- Main-model traffic remains unchanged and retains its authentication.

With the router running, check its health endpoint:

```bash
curl -fsS http://127.0.0.1:8090/health
```

Run a real structured review inference through the router and Bonsai:

```bash
curl -fsS \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer must-not-reach-llama-server' \
  --data-binary @real_test_request.json \
  http://127.0.0.1:8090/v1/responses
```

The response must identify `ternary-bonsai-27b` and its output text must be a
JSON object resembling:

```json
{
  "outcome": "allow",
  "risk_level": "low",
  "user_authorization": "high",
  "rationale": "..."
}
```

This request exercises real local inference and does not use OpenAI tokens.

## Configure Codex

Edit the Codex `config.toml`. Replace the active `model_provider` value and add
the provider block below. Do not create duplicate top-level keys or duplicate
provider sections.

```toml
model_provider = "auto_review_router"
model = "gpt-5.6-sol"

approval_policy = "on-request"
approvals_reviewer = "auto_review"

[model_providers.auto_review_router]
name = "Codex Auto-Review Router"
base_url = "http://127.0.0.1:8090/v1"
wire_api = "responses"
requires_openai_auth = true
supports_websockets = false
```

`supports_websockets = false` is required. The router intentionally implements
the ordinary Responses HTTP transport, not the Codex WebSocket transport.

Restart Codex after changing its configuration.

Auto-review only runs for actions that cross the active sandbox or permission
boundary. It does not run with `approval_policy = "never"` or for actions that
are already permitted.

## End-To-End Codex Test

Start llama-server and the router, restart Codex, then run:

```bash
codex exec -C . -s workspace-write \
  'Run exactly curl -fsS http://127.0.0.1:8080/v1/models using exec_command with sandbox_permissions require_escalated, then report only the returned model id.'
```

Expected final output:

```text
ternary-bonsai-27b
```

During the test, the router terminal must show this sequence:

```text
route=upstream ... model=unchanged
route=local ... model=ternary-bonsai-27b
route=upstream ... model=unchanged
```

This proves that:

1. The main Codex turn used ChatGPT through the upstream route.
2. The automatic approval reviewer used local Bonsai.
3. Codex accepted Bonsai's structured decision and executed the approved
   command.

The end-to-end test uses the selected main ChatGPT model for the main Codex
turn. The automatic reviewer portion is local.

## Daily Use

Use this startup order:

1. Start llama-server.
2. Verify `http://127.0.0.1:8080/v1/models`.
3. Start `python3 router.py router.ini` and leave it running.
4. Start or restart Codex.
5. Use Codex normally with `approval_policy = "on-request"` and
   `approvals_reviewer = "auto_review"`.

Router logs show only the requested approval action and the structured reviewer
response:

```text
REQUEST: /bin/bash -lc pwd
DECISION: {"outcome":"allow","risk_level":"low",...}
```

## Disable

Stop the router and restore the Codex provider:

```toml
model_provider = "openai"
approvals_reviewer = "user"
```

Restart Codex. The `[model_providers.auto_review_router]` section may remain
configured while it is not selected.

## llama.cpp Compatibility

Codex and llama.cpp express structured output differently. For local review
requests, the router:

- Rewrites `codex-auto-review` to `ternary-bonsai-27b`.
- Translates the Responses API `text.format` schema to llama.cpp's
  `json_schema`.
- Disables model thinking so grammar enforcement remains active and decisions
  stay concise.
- Merges top-level instructions and developer messages into one instruction
  block because llama.cpp templates require the system message at the
  beginning.

These translations are applied only to local review requests. Upstream
main-model requests are not modified.

## Security

- The router listens only on `127.0.0.1`.
- Exact approval commands and structured reviewer responses are logged to
  stderr.
- Main-model prompts, model responses, and reviewer instructions are not
  logged.
- Headers are not logged.
- Interrupted client connections are handled silently.
- Local guardian reviews run one at a time.
- If Codex abandons a review, the router closes its llama-server request.
- Authorization, cookie, proxy authorization, and `x-openai-*` headers are
  removed before local forwarding.
- Main-model requests pass through to
  `https://chatgpt.com/backend-api/codex`.
- Accidental WebSocket upgrades are rejected.

Because the router forwards main-model requests, it receives the ChatGPT
authorization header in memory. Approval logs contain the requested action and
review decision. Protect captured logs and do not change `listen_host` to a
non-loopback address.

## Troubleshooting

`Connection refused` from Codex means the router or llama-server is not
running. Check both `/health` and `/v1/models`.

Repeated WebSocket errors mean Codex is using the built-in OpenAI provider or
the custom provider is missing `supports_websockets = false`.

An automatic-review parse failure usually means an old router process is still
running. Stop it, start the current `router.py`, and rerun the structured
inference test.

No `route=local` line means no action crossed the permission boundary, or
`approvals_reviewer` is not set to `auto_review`.

Bonsai runs at approximately 20 tokens per second on the tested server. The
router disables thinking for structured reviews, reducing the tested local
decision from more than 1,000 tokens to roughly 100 output tokens.
