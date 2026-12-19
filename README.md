# cli-model-gateway

A local model gateway for macOS. Subscription CLIs (`gemini-web`, `claude`, `codex`, `grok-web`) are exposed as an OpenAI-compatible API, with Solo Enterprise for agentgateway in front to provide tier aliases, failover and a UI.

## Architecture

```
client
  |  OpenAI API, model: high | medium | low | image | grok
  v
Solo Enterprise for agentgateway   127.0.0.1:18790 (proxy), 127.0.0.1:18791 (UI)
  |                                        \
  v                                         v
cli-openai-bridge  127.0.0.1:18780       OpenRouter (overflow, image, grok fallback)
  |
  v
gemini-web | claude | codex | grok-web   (local CLIs, one run per request)
```

| Directory | Contents |
| --- | --- |
| `cli-openai-bridge/` | Node.js bridge that runs each chat completion through a local CLI. No npm dependencies. |
| `gemini-web/` | `gemini-web` CLI, which drives gemini.google.com with Playwright and a local browser profile. |
| `grok-web/` | `grok-web` CLI, which drives grok.com the same way. |
| `agentgateway/` | `agentgateway.yaml` and `scripts/run-agentgateway.sh`. |
| `launchd/` | LaunchAgents for the bridge and for agentgateway. |
| `scripts/` | `install-macos.sh`, which installs and restarts the LaunchAgents. |

This repository is the canonical runtime: the LaunchAgents, the run script and the `gemini-web` and `grok-web` launchers all run the code in `/Users/tomorourke/code/cli-model-gateway`. The earlier standalone checkouts (`~/code/cli-openai-bridge`, `~/code/gemini-web-cli` and `~/code/grok-web-cli`) are no longer used.

Everything listens on loopback only. Remote access goes through Tailscale (see below).

## Solo Enterprise for agentgateway

`agentgateway/agentgateway.yaml` targets standalone [Solo Enterprise for agentgateway](https://docs.solo.io/agentgateway/standalone/latest/) v2026.12.2.

- Gateway `cli` on `127.0.0.1:18790` serves the OpenAI paths, such as `POST /v1/chat/completions`.
- Gateway `ui` on `127.0.0.1:18791` serves the enterprise UI.
- A SQLite database at `~/.config/agentgateway/data.db` backs the UI's Analytics and Logs pages.
- Admin and stats listeners are on `127.0.0.1:15000` and `127.0.0.1:15020`.

Clients request an alias, not a concrete model:

| Alias | Tried in order |
| --- | --- |
| `high` | `gemini-carbon`, `claude-primary-opus`, `claude-secondary-opus`, `codex-astra`, OpenRouter `anthropic/claude-opus-5.5`, `grok-web-expert` |
| `medium` | `gemini-neon`, `claude-primary-sonnet`, `claude-secondary-sonnet`, `codex-astra`, OpenRouter `anthropic/claude-sonnet-5.5`, `grok-web-expert` |
| `low` | `gemini-hydrogen`, `claude-primary-sonnet`, `claude-secondary-sonnet`, `codex-astra`, OpenRouter `anthropic/claude-sonnet-5.5`, `grok-web-expert` |
| `image` | OpenRouter `google/gemini-nano-banana-3` (direct) |
| `grok` | `grok-web-expert`, OpenRouter `x-ai/grok-4.7` |

`high`, `medium`, `low` and `grok` are virtual models with failover. The order in every tier is Gemini, the primary Claude account, the secondary Claude account, Codex, OpenRouter, then grok.com through `grok-web` as the last resort. One 429 or 5xx evicts a target for 600 seconds, the same as the request timeout, so a target that has failed is not tried again by the same request. The retry policy (11 retries after the first attempt) moves the request to the next target, so a single request can cascade through all six, even if each takes two attempts before it is evicted. In the slowest case, where five targets each run into the 120 second bridge timeout, nothing is left of the 600 second request timeout for the last; a Claude profile that is not configured or closed by its usage gate answers 503 at once and costs no time.

The explicit `grok` alias asks for Grok itself: it goes to grok.com through `grok-web` (model `grok-web-expert`, the Expert mode of the model picker) and falls back to OpenRouter `x-ai/grok-4.7`, which is the internal model `or-grok` (a model and a virtual model cannot share a name). `grok-web-fast` (Fast mode) exists as an internal model and on the bridge, but no alias uses it.

Without an `OPENROUTER_API_KEY` the gateway runs `agentgateway/agentgateway.no-openrouter.yaml`, which is generated from `agentgateway.yaml` without the OpenRouter models and targets: the tiers then end `codex-astra`, `grok-web-expert`, `grok` routes to `grok-web-expert` only, `image` does not exist, and nothing is ever sent to OpenRouter. After editing `agentgateway.yaml`, regenerate it with `node agentgateway/scripts/generate-no-openrouter.mjs` (a test fails when the two are out of sync).

Both configs load `agentgateway/costs-local-zero.json` through `config.modelCatalog`. It is an overlay on the built-in cost catalog that sets the input and output rates of the CLI-backed models (provider `custom`, including the four Claude profile models) to 0, because they run on subscriptions. OpenRouter models keep their built-in prices.

Timeouts form a hierarchy, so that a hung CLI fails over instead of using up the whole request:

| Setting | Value | Bounds |
| --- | --- | --- |
| `--timeout` passed to `gemini-web` and `grok-web` | 100 seconds | waiting for the reply, so the CLI reports its own timeout before the bridge has to stop it |
| `BRIDGE_TIMEOUT_MS` (bridge) | 120 seconds | one request in the bridge, including time spent in its queue, after which the bridge stops the CLI and answers 503 |
| `llm.policies.timeout.backendRequestTimeout` | 150 seconds | one attempt against one target |
| `llm.policies.timeout.requestTimeout` | 600 seconds | the whole request, across all retries |

## Claude accounts (profiles)

The bridge can run Claude under more than one account. Each account is a profile with its own Claude config directory, listed in `~/.config/agentgateway/claude-profiles.json` (or `CLAUDE_PROFILES_FILE`); `claude-profiles.example.json` is a starting point, and `claude-profiles.json` is git-ignored:

```sh
cp claude-profiles.example.json ~/.config/agentgateway/claude-profiles.json
CLAUDE_CONFIG_DIR=~/.claude-secondary claude    # sign in to the second account once
```

The gateway tiers try `/claude/primary` and then `/claude/secondary`. Without a profiles file there is a single profile, `primary`, using the normal `~/.claude` login exactly as before, and `/claude/secondary` answers 503 `claude_profile_not_configured`, so the tiers skip it. A profile with `maxUsagePct` has a usage gate: the bridge reads the account's five-hour and seven-day utilization through the CLI's `get_usage` control request, which makes no model call, and closes the profile (503) once either reaches the cap, when a live request reports overage use (`blockOverage`), or whenever no fresh, valid reading is available. It fails closed: an unreadable reading or an invalid profiles file closes the route, so traffic fails over instead of running up the account. `GET http://127.0.0.1:18780/claude/profiles/status` shows each profile's state. See `cli-openai-bridge/README.md` for the file format and the exact rules.

## grok-web

`grok-web` drives grok.com with a browser profile that you sign in to once (`grok-web login`). The bridge serves it on `/grok/v1/chat/completions` as `grok-web-expert` and `grok-web-fast`, one request at a time, and always passes `--model`, because the model chosen in the picker persists in the profile between prompts.

When grok.com is signed out, has no profile yet, or shows a Cloudflare check, `grok-web` exits with code 41 (with `--json`: `{"ok":false,"error":"relogin_required","reason":"..."}`). The bridge turns that into HTTP 503 with the error code `grok_relogin_required`, so agentgateway marks the target unhealthy and fails over: the tiers simply stop there, and `grok` goes to OpenRouter. A `grok-web` timeout (exit code 4) is 503 `cli_timeout`, as for `gemini-web`. Nothing recovers by itself: someone has to run `grok-web login` on the machine.

For an alerter, `grok-web` keeps `~/.grok-web-cli/auth-state.json` (mode 0600, written atomically). While a new login is needed it holds:

```json
{"status":"relogin_required","reason":"cloudflare_challenge","since":"2026-12-19T10:00:00.000Z","notified":false}
```

`reason` is `signed_out`, `cloudflare_challenge` or `no_profile`. An alerter reads the file, and if `status` is `relogin_required` and `notified` is `false`, sends one alert and sets `notified` to `true`; later failures keep `since` and `notified`. After the next successful reply or login the file is reset to `{"status":"ok","lastOk":"..."}`. Timeouts and other errors do not change it. See `grok-web/README.md` for the details.

## Setup on macOS

Requirements: Node.js 20 or later (the LaunchAgent expects `/opt/homebrew/bin/node`), Google Chrome, and the `claude` and `codex` CLIs signed in.

1. Install `gemini-web` and sign in once. The launcher is linked, not copied, so it always runs the code in this repository:

   ```sh
   cd gemini-web && npm ci --omit=dev
   mkdir -p ~/.local/bin && ln -sf "$PWD/gemini-web.sh" ~/.local/bin/gemini-web
   gemini-web login
   ```

   The same for `grok-web`:

   ```sh
   cd grok-web && npm ci --omit=dev
   ln -sf "$PWD/grok-web.sh" ~/.local/bin/grok-web
   grok-web login
   ```

2. Install the Solo Enterprise for agentgateway binary to `~/.agentgateway/bin/agentgateway`, following the `setup/install/binary` page of the docs.

3. Create the env file (next section).

4. Install the LaunchAgents:

   ```sh
   scripts/install-macos.sh
   ```

`scripts/install-macos.sh` can be run again at any time, for example after pulling changes. It checks Node.js and the agentgateway binary, runs `npm ci --omit=dev` in `gemini-web` and `grok-web` where `node_modules` is missing, lints both plists, copies them to `~/Library/LaunchAgents`, restarts both agents, stops the `gemini-web` and `grok-web` daemons so that they reload their code, and sets `~/.gemini-web-cli` and `~/.grok-web-cli` to mode 0700 with 0600 files (inside `~/.grok-web-cli/profile`, the browser profile, only the directory itself is touched). It does not read or print secrets.

The plists contain the absolute path `/Users/tomorourke/code/cli-model-gateway`; the install script refuses to run from any other location. `run-agentgateway.sh` uses the `agentgateway.yaml` in its parent directory, and `gemini-web.sh` and `grok-web.sh` run the `bin/gemini-web.js` and `bin/grok-web.js` beside them. Set `AGENTGATEWAY_CONFIG` or `AGENTGATEWAY_BIN` to override the run script.

## Env file

Secrets live outside the repository in `~/.config/agentgateway/env`:

```sh
(
  umask 077
  mkdir -p ~/.config/agentgateway
  cat > ~/.config/agentgateway/env <<'ENV'
ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=<your licence key>
OPENROUTER_API_KEY=<optional>
ENV
)
```

`run-agentgateway.sh` reads this file as data and never executes it. Only `KEY=VALUE` lines for `ENTERPRISE_AGENTGATEWAY_LICENSE_KEY` and `OPENROUTER_API_KEY` are used; the value may be wrapped in single or double quotes, comments and blank lines are skipped, and every other line is ignored. Nothing from the file is printed. The script refuses to start, naming the file, if it is a symbolic link, is not owned by you, or can be accessed by group or others (`chmod 600` fixes the last). It also sets `umask 077`, so the SQLite database is created private.

`ENTERPRISE_AGENTGATEWAY_LICENSE_KEY` is required. `OPENROUTER_API_KEY` is optional: without it `run-agentgateway.sh` starts the gateway with `agentgateway.no-openrouter.yaml` (unless `AGENTGATEWAY_CONFIG` is set), exports no placeholder key, and the CLI-backed models work as normal. Never put either key in `agentgateway.yaml` or commit them. The `.gitignore` excludes env files, keys and databases.

## launchd

| Agent | Runs | Log |
| --- | --- | --- |
| `com.tomorourke.cli-openai-bridge` | the bridge on `127.0.0.1:18780` | `~/Library/Logs/cli-openai-bridge.log` |
| `com.tomorourke.agentgateway-cli` | `run-agentgateway.sh` | `~/Library/Logs/agentgateway-cli.log` |

Both start at login and are restarted if they exit. `scripts/install-macos.sh` installs and restarts them. The bridge agent runs `cli-openai-bridge/src/server.js` from this repository with `GEMINI_WEB_BIN` set to `gemini-web/gemini-web.sh` and `GROK_WEB_BIN` set to `grok-web/grok-web.sh`, so neither depends on what `~/.local/bin` links to.

To stop one: `launchctl bootout gui/$(id -u)/<label>`.

## Tailscale serve

Expose the proxy and the UI to your tailnet over HTTPS, without opening either to the public internet:

```sh
tailscale serve --bg --https=8448 http://127.0.0.1:18790   # proxy
tailscale serve --bg --https=8449 http://127.0.0.1:18791   # UI
tailscale serve status
```

Clients on the tailnet then use `https://<machine>.<tailnet>.ts.net:8448/v1` as the OpenAI base URL, and the UI is at `https://<machine>.<tailnet>.ts.net:8449/`.

Note: neither the proxy nor the UI has any authentication of its own. Once served this way, every device and user that your tailnet access controls allow to reach these ports can use the models and change the gateway through the UI. Access control is entirely the tailnet's, so restrict both ports with Tailscale grants or ACLs.

## Running tests

```sh
(cd cli-openai-bridge && npm test)           # no dependencies needed
(cd gemini-web && npm ci && npm test)
(cd grok-web && npm test)
```

No test suite calls the real CLIs or a real browser session, and none needs port 18780 to be free.

## Smoke test

`scripts/smoke-test.sh` checks the running stack end to end and prints one `PASS` or `FAIL` line per check: each backend through the bridge (`gemini-carbon`, `gemini-neon`, `gemini-hydrogen`, `claude-opus`, `claude-sonnet`, `codex-astra`, `grok-web-expert`, `grok-web-fast`), `claude-opus` and `claude-sonnet` on the `primary` and `secondary` Claude profiles (a profile that is not configured or is closed by its usage gate is reported as `SKIP`), the profile status endpoint, the tiers `high`, `medium` and `low` and the `grok` alias through the gateway (for `grok` it reports which backend model answered), streaming on `low`, the UI and the model list. It uses the Tailscale URLs on ports 8448 and 8449 and falls back to `127.0.0.1:18790` and `127.0.0.1:18791` when they cannot be reached. It exits non-zero if any check fails. It sends real prompts, so it uses a little subscription quota.
