# cli-openai-bridge

A small OpenAI-compatible HTTP bridge. Each chat completion request is run through a local CLI (`gemini-web`, `claude`, `codex` or `grok-web`) and the reply is returned as OpenAI-format JSON. It uses only the Node.js standard library (Node 20 or later, no npm dependencies).

It is meant to sit behind agentgateway, which handles failover between vendors. The bridge only maps CLI failures to the status codes that trigger failover (429 and 5xx).

## Running

```sh
npm start          # node src/server.js, listens on 127.0.0.1:18780
```

```sh
curl -s http://127.0.0.1:18780/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"gemini-neon","messages":[{"role":"user","content":"Hello"}]}'
```

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/healthz` | `{"status":"ok","models":[...]}` |
| GET | `/v1/models` | OpenAI model list, all models |
| GET | `/<provider>/v1/models` | Models of one provider |
| POST | `/v1/chat/completions` | `model` is required |
| POST | `/<provider>/v1/chat/completions` | `model` is optional, see below |

`<provider>` is `gemini`, `claude`, `codex` or `grok`.

With `"stream": true` the reply is sent as server-sent events: one chunk holding the full text, one final chunk with `finish_reason: "stop"`, then `data: [DONE]`. The CLI has always finished by then, so errors are returned as ordinary JSON with a non-200 status, never as SSE.

## Model names

Model names are case-insensitive.

| Model | Command |
| --- | --- |
| `gemini-carbon` | `gemini-web --model carbon --json` |
| `gemini-neon` | `gemini-web --model neon --json` |
| `gemini-hydrogen` | `gemini-web --model hydrogen --json` |
| `claude-opus` | `claude -p --model opus --output-format json --tools "" --no-session-persistence` |
| `claude-sonnet` | as above with `--model sonnet` |
| `claude-fable` | as above with `--model fable` |
| `codex-astra` | `codex exec --skip-git-repo-check --ephemeral -s read-only -m gpt-6.3-astra -o <tmpfile> -` |
| `grok-web-expert` | `grok-web --model Expert --json` |
| `grok-web-fast` | `grok-web --model Fast --json` |

Tier aliases: `high`, `medium` and `low`.

| Path | `high` | `medium` | `low` | model missing or `*` |
| --- | --- | --- | --- | --- |
| `/v1/...` | `gemini-carbon` | `gemini-neon` | `gemini-hydrogen` | 400 (missing), 404 (`*`) |
| `/gemini/v1/...` | `gemini-carbon` | `gemini-neon` | `gemini-hydrogen` | `gemini-neon` |
| `/claude/v1/...` | `claude-opus` | `claude-sonnet` | `claude-sonnet` | `claude-sonnet` |
| `/codex/v1/...` | `codex-astra` | `codex-astra` | `codex-astra` | `codex-astra` |
| `/grok/v1/...` | `grok-web-expert` | `grok-web-expert` | `grok-web-fast` | `grok-web-expert` |

Using a provider path with a model of a different provider returns 400. The tier tables live in `src/models.js`.

## How a request is run

- The messages are flattened into one plain-text prompt: system and developer messages first, then every other message in order, each labelled by role (`System:`, `User:`, `Assistant:`) and separated by blank lines. Only text parts of array content are used.
- The prompt is written to the CLI's stdin. The CLI is started with `child_process.spawn` without a shell, in an empty temporary directory that is removed afterwards.
- Each CLI runs in its own process group. On a timeout, a client disconnect or bridge shutdown the whole group gets SIGTERM, then SIGKILL after a short grace period, so descendants of the CLI are stopped too. The shared `gemini-web` and `grok-web` daemons are detached from the client's group and are never killed by the bridge. A descendant that keeps the output pipes open cannot hold up the reply.
- On SIGTERM or SIGINT the bridge stops accepting connections, stops the running CLIs and exits. If the bridge exits in any other way (an uncaught exception, for example), the process groups of the CLIs still running are killed synchronously on the way out. Only a SIGKILL of the bridge itself can leave a CLI behind.
- `claude` runs with `--tools ""` and `--strict-mcp-config` (without `--mcp-config`), so it has no built-in tools and loads no MCP server from your user or project settings. `codex exec` runs with `-s read-only` and `--ignore-user-config`, so `~/.codex/config.toml` (including any MCP servers in it) is not loaded while the login in `~/.codex` is still used. Note that codex can still read files and run read-only commands as your user.
- `gemini-web` calls are serialised (one browser profile), and so are `grok-web` calls, independently of `gemini-web`. `claude` and `codex` calls share a concurrency limit. Each of the three has a waiting queue of at most `BRIDGE_MAX_QUEUE` requests; when it is full the bridge answers 503 `bridge_busy`. A queued request whose client disconnects is dropped straight away. The `BRIDGE_TIMEOUT_MS` deadline starts when the request arrives: a request leaving the queue gives its CLI only the time that is left, and one whose deadline has already passed gets 503 `bridge_busy` without the CLI being run.
- stdout and stderr of a CLI are each capped at 8 MiB. Beyond that the CLI is stopped and the bridge answers 503 `cli_output_too_large`.
- `gemini-web` keeps its current mode when the requested one cannot be selected, and reports the mode it read from the page in the `activeMode` field of its JSON (null when it could not be read). The bridge checks that field against the requested tier (`carbon`, `neon`, `hydrogen`, or the equivalent consumer labels Pro, Thinking, Fast) and answers 503 `gemini_model_mismatch` when it differs or is null, so that agentgateway fails over instead of returning a mislabelled answer. For an older `gemini-web` that does not report `activeMode`, the `model` field is checked as before.
- `gemini-web` is called with `--timeout 100`, so it gives up on a slow reply by itself (exit 4, 503 `cli_timeout`) before the bridge's 120 second limit.
- `grok-web` is called with `--model Expert` or `--model Fast` on every request, because the model chosen in the grok.com picker persists in the browser profile between prompts, and with `--json --timeout 100`. Its JSON is `{"ok":true,"response":"...","model":"...","durationMs":N}` or `{"ok":false,"error":"<code>","reason":"..."}`. `model` is the picker label that `grok-web` read from the page (the requested name when it could not be read); if it names another model the bridge answers 503 `grok_model_mismatch`.
- Token usage is taken from the CLI output when present (claude), otherwise it is reported as zeros.

## Environment variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `BRIDGE_PORT` | `18780` | Listening port. `0` binds an ephemeral port; the start-up line logs the port actually bound. Anything that is not a port stops the bridge at start-up |
| `BRIDGE_HOST` | `127.0.0.1` | Listening host. Non-loopback hosts are refused unless `BRIDGE_ALLOW_NONLOOPBACK=1` |
| `BRIDGE_ALLOW_NONLOOPBACK` | unset | Set to `1` to allow a non-loopback `BRIDGE_HOST` |
| `BRIDGE_TIMEOUT_MS` | `120000` | Per-request deadline, counted from the arrival of the request and so including queue time. The CLI's process group is killed and 503 is returned. Keep it below agentgateway's `backendRequestTimeout` (150s) |
| `BRIDGE_MAX_CONCURRENT` | `4` | Maximum concurrent `claude` and `codex` runs |
| `BRIDGE_MAX_QUEUE` | `32` | Maximum waiting requests per queue (one for `gemini-web`, one for `grok-web`, one shared by `claude` and `codex`). `0` means no waiting: a request that cannot start at once gets 503 `bridge_busy` |
| `BRIDGE_CAPS` | unset (off) | Local caps, for example `gemini-carbon=10/5h,gemini-neon=30/5h,gemini-hydrogen=100/5h`. Units: `s`, `m`, `h`, `d` |
| `BRIDGE_CAPS_STATE` | `~/.cli-openai-bridge/caps.json` | State file for the caps |
| `GEMINI_WEB_BIN` | `gemini-web` | Binary name or path, resolved via `PATH` |
| `CLAUDE_BIN` | `claude` | Binary name or path |
| `CODEX_BIN` | `codex` | Binary name or path |
| `GROK_WEB_BIN` | `grok-web` | Binary name or path, resolved via `PATH` |

Caps are a sliding window per model. When a cap is exceeded the bridge returns 429 without calling the CLI. A slot is taken immediately before the CLI is dispatched, after the request has left the queue, so a request that is dropped while waiting costs nothing.

Cap acquisitions are persisted to `BRIDGE_CAPS_STATE` so that a restart does not reset the windows. The file is replaced atomically (temporary file, then rename) with mode 0600, and its directory is created with mode 0700. Unexpired entries are reloaded at startup; a missing or corrupt file simply means no history.

`BRIDGE_CAPS` is validated at startup and the bridge refuses to start, with a message naming the entry, if a model name is unknown (use bridge model names, not tier aliases), a model is listed twice, the window is zero, or a number is not a plain safe integer. A count of `0` is allowed and blocks the model locally.

## Errors

Errors use the OpenAI shape `{"error":{"message":"...","type":"...","code":"..."}}`.

| Status | When |
| --- | --- |
| 400 | Invalid JSON, missing or empty `messages`, missing `model` on `/v1/...`, model belongs to another provider |
| 404 | Unknown path, or unknown model (`code: "model_not_found"`) |
| 405 | Wrong method on a known path |
| 429 | The CLI reported a rate limit, quota or usage limit, or a local cap was exceeded |
| 503 | Not signed in, binary missing, timeout, browser launch failure, too much output (`cli_output_too_large`), full queue or deadline passed while queued (`bridge_busy`), wrong Gemini model (`gemini_model_mismatch`), wrong Grok model (`grok_model_mismatch`), grok.com needing a new login (`grok_relogin_required`) or any other CLI failure |

A failure is classified as 429 only from the CLI's stderr and from structured error fields of its JSON (the `result` of a `claude` reply with `is_error`), never from answer text on stdout. Besides the usual wording (rate limit, quota, usage limit, too many requests), a numeric `429` and `resource_exhausted` or `RESOURCE_EXHAUSTED` count as rate limits.

`gemini-web` exit codes 3 (not signed in) and 4 (timed out) give 503 unless stderr shows a rate limit, in which case 429 wins.

`grok-web` exit code 41, or `"error":"relogin_required"` in its JSON, means that grok.com is signed out, has no browser profile yet or shows a Cloudflare check. The bridge answers 503 `grok_relogin_required`, so agentgateway treats the target as unhealthy and fails over until someone runs `grok-web login`. Exit code 4 (timed out) gives 503 `cli_timeout`, and any other failure 503 `cli_error`. The `reason` in the JSON is not echoed.

CLI output is used only to classify a failure. It is never echoed in a response or written to the log. The log is one line per request: time, method, path, model, status and duration.

## agentgateway config and tier aliases

`../agentgateway/agentgateway.yaml` is a config for standalone [Solo Enterprise for agentgateway](https://docs.solo.io/agentgateway/standalone/latest/) v2026.12.2 that sits in front of the bridge. It defines two loopback gateways:

| Gateway | Address | Purpose |
| --- | --- | --- |
| `cli` | `127.0.0.1:18790` | LLM proxy, serves the usual OpenAI paths such as `POST /v1/chat/completions` |
| `ui` | `127.0.0.1:18791` | Dedicated gateway for the enterprise UI |

The UI's Analytics and Logs pages are backed by a SQLite database at `~/.config/agentgateway/data.db` (`config.database.url`). The licence key is read from `ENTERPRISE_AGENTGATEWAY_LICENSE_KEY` in the environment and is never stored in the config file.

Clients ask for a tier instead of a bridge model:

| Alias | Tried in order |
| --- | --- |
| `high` | `gemini-carbon`, `claude-opus`, `codex-astra`, OpenRouter `anthropic/claude-opus-5.5`, `grok-web-expert` |
| `medium` | `gemini-neon`, `claude-sonnet`, `codex-astra`, OpenRouter `anthropic/claude-sonnet-5.5`, `grok-web-expert` |
| `low` | `gemini-hydrogen`, `claude-sonnet`, `codex-astra`, OpenRouter `anthropic/claude-sonnet-5.5`, `grok-web-expert` |
| `grok` | `grok-web-expert`, OpenRouter `x-ai/grok-4.7` |

Each alias is a virtual model with failover routing. A single 429 or 5xx from a target evicts it for 600 seconds (`consecutiveFailures: 1`; the same as the request timeout, so a failed target is not tried again within one request), and the retry policy (9 retries after the first attempt, on 429, 500, 502, 503 and 504) sends the same request to the next target, so one cold request can cascade through all five even if each target takes two attempts before it is evicted. The backend timeout is 150 seconds per attempt, above the bridge's 120 second `BRIDGE_TIMEOUT_MS`, and the request timeout is 600 seconds across all retries. The admin and stats listeners are bound to `127.0.0.1:15000` and `127.0.0.1:15020`.

`grok` asks for Grok explicitly: `grok-web-expert` first, then OpenRouter `x-ai/grok-4.7` (the internal model `or-grok`). One more model can be requested directly and goes straight to OpenRouter: `image` (`google/gemini-nano-banana-3`). The bridge models themselves are internal, so they are reachable only through the aliases.

The OpenRouter models read `OPENROUTER_API_KEY` from the environment of the agentgateway process. The bridge needs no key. Rate limits are not set in this file.

`../agentgateway/agentgateway.no-openrouter.yaml` is the same configuration without the OpenRouter models and failover targets: the tiers end `codex-astra`, `grok-web-expert`, and `grok` routes to `grok-web-expert` only. It is generated by `node ../agentgateway/scripts/generate-no-openrouter.mjs` (`--check` reports whether it is up to date) and is used when no OpenRouter key is configured.

Both files set `config.modelCatalog` to `../agentgateway/costs-local-zero.json` (by absolute path), an overlay on the built-in cost catalog that gives the nine bridge models, under provider `custom`, input and output rates of 0.

```sh
~/.agentgateway/bin/agentgateway -f ../agentgateway/agentgateway.yaml
```

## Running under launchd

`../launchd/` holds two macOS LaunchAgents that start at login and are restarted if they exit (`RunAtLoad` and `KeepAlive`). The paths in them are absolute and assume the repository lives at `/Users/tomorourke/code/cli-model-gateway`.

| Agent | Runs | Log |
| --- | --- | --- |
| `com.tomorourke.cli-openai-bridge` | `/opt/homebrew/bin/node cli-openai-bridge/src/server.js` on `127.0.0.1:18780` | `~/Library/Logs/cli-openai-bridge.log` |
| `com.tomorourke.agentgateway-cli` | `agentgateway/scripts/run-agentgateway.sh` | `~/Library/Logs/agentgateway-cli.log` |

The bridge agent sets `GEMINI_WEB_BIN` to `gemini-web/gemini-web.sh` and `GROK_WEB_BIN` to `grok-web/grok-web.sh` in this repository, and `BRIDGE_CAPS` to `gemini-carbon=10/5h,gemini-neon=30/5h,gemini-hydrogen=100/5h`. Once a Gemini model has used its allowance for the 5 hour window the bridge answers 429 without calling the CLI, and agentgateway fails over to the next target. Edit the plist and reload the agent to change the caps.

`agentgateway/scripts/run-agentgateway.sh` sets `umask 077`, reads `ENTERPRISE_AGENTGATEWAY_LICENSE_KEY` and optionally `OPENROUTER_API_KEY` from `~/.config/agentgateway/env` if it exists (the file is parsed, never executed, and must be a regular file that only you can access), creates `~/.config/agentgateway` so SQLite can create `data.db`, then runs `~/.agentgateway/bin/agentgateway -f` with a config from its parent directory: `agentgateway.yaml` when `OPENROUTER_API_KEY` is set, otherwise `agentgateway.no-openrouter.yaml`, in which case no placeholder key is exported and no request can reach OpenRouter. Set `AGENTGATEWAY_BIN` to use a different binary and `AGENTGATEWAY_CONFIG` to use a different config file in both cases.

Install or refresh both agents with `scripts/install-macos.sh` from the repository root (see the top-level README).

To stop one, use `launchctl bootout gui/$(id -u)/<label>`.

## Tests

```sh
npm test           # node --test
```

The tests use `node:test` and `node:assert`. They never call the real CLIs: the `*_BIN` variables point at `fixtures/fake-cli.js` (`GROK_WEB_BIN` at `fixtures/fake-grok-web.js`, the same stand-in in its `grok-web` role), which reports how it was invoked and can simulate failures, and a few tests inject a fake runner through `createApp({ run })`. `test/run-agentgateway.test.js` runs the agentgateway run script and the `gemini-web` and `grok-web` launchers against stand-in binaries with a scratch `HOME`, and checks that the two gateway configs and the cost overlay stay consistent. Servers started by the tests use ephemeral ports (`BRIDGE_PORT=0`), so the suite passes while the real bridge is listening on 18780.
