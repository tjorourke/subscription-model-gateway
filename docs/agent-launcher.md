# agent-launcher

`scripts/agent-launcher` is one front door to `claude`, `codex` and `opencode`. It runs a prompt through them in order and moves to the next one when a CLI hits a quota or rate limit, has expired auth, is missing, exits non-zero or times out. The `opencode` step sends the request to a tier on the gateway from this repo, and the gateway chooses the backend that serves it.

It is a single Python 3 file with no third-party dependencies.

`scripts/agent-loop` is a symlink to `scripts/agent-launcher`, so older commands and scripts that call `agent-loop` keep working.

## Claude through the gateway

For every `claude` launch, one-shot or interactive, agent-launcher points `ANTHROPIC_BASE_URL` at the gateway and removes `ANTHROPIC_AUTH_TOKEN` and `ANTHROPIC_API_KEY` from the claude environment. Claude Code then sends its own subscription OAuth login through the gateway, and the gateway passes it on to `api.anthropic.com`. Old `oauth-tools-*` model pins left in `ANTHROPIC_MODEL`, `ANTHROPIC_DEFAULT_*_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL` or `CLAUDE_CODE_SUBAGENT_MODEL` are removed as well, because Anthropic would reject them as model names. Real model names in those variables are kept.

By default the base URL is `http://127.0.0.1:18790`. Set `AGENT_LAUNCHER_ANTHROPIC_BASE_URL` to the gateway you use, for example a Tailscale address on port 8448. Set it to an empty string to leave `ANTHROPIC_BASE_URL` as your environment has it.

If one Claude profile hits a rate limit or its login has expired, agent-launcher tries the next signed-in Claude profile, then codex, then opencode.

## Prerequisites

- `claude`, `codex` and `opencode` installed and signed in. A missing CLI is skipped, so you can start with fewer.
- Python 3.
- The gateway from this repo running. The OpenAI-compatible proxy listens on `http://127.0.0.1:18790/v1`.

## Installing

```sh
cp scripts/agent-launcher ~/.local/bin/agent-launcher
chmod +x ~/.local/bin/agent-launcher
ln -sf agent-launcher ~/.local/bin/agent-loop
```

Make sure `~/.local/bin` is on your `PATH`. Then check the setup:

```sh
agent-launcher tiers
```

This prints the gateway status, the tiers it serves, the failover order, the binaries found and the Claude profiles.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGENT_LOOP_GATEWAY_URL` | `http://127.0.0.1:18790` | Gateway base URL. `/v1` is added by the script. |
| `AGENT_LOOP_AGENTIC_SPEND_URL` | unset | Optional Agentic Spend base URL for headroom ranking. Unset or empty disables it and no request is made. `AGENT_LOOP_SPEND_URL` is still read as an older name. |
| `AGENT_LOOP_OPENCODE_MODEL` | detected | Model passed to `opencode`, as `provider/tier`. Without it the provider is taken from your opencode config, preferring `agentgateway`. |
| `AGENT_LOOP_CLAUDE_PROFILE` | unset | Claude profile to try first. Same values as `--claude-profile`. |
| `AGENT_LOOP_ANTHROPIC_BASE_URL` | `http://127.0.0.1:18790` | `ANTHROPIC_BASE_URL` for claude launches. Empty leaves the environment unchanged. |
| `AGENT_LOOP_CODEX_SANDBOX` | unset (full access) | Set to `workspace-write` or `read-only` to put codex back in a sandbox. See [Codex access](#codex-access). |
| `AGENT_LOOP_CALLER` | unset | Caller name used when neither `--caller` nor a notify bot is given. |

Other optional variables: `AGENT_LOOP_CONFIG` (path of the config file), `AGENT_LOOP_GATEWAY_CONFIG` (a gateway config file to read tier names from when the gateway is down), `AGENT_LOOP_TIERS` (comma-separated tier list), `AGENT_LOOP_OTLP_ENDPOINT` (or the standard `OTEL_EXPORTER_OTLP_*` variables, for advisor traces) and `AGENT_LOOP_NOTIFY_URL` (webhook for `--plan-preview`; nothing is posted unless it is set).

Each `AGENT_LOOP_*` variable in this table can also be written as `AGENT_LAUNCHER_*`. State, including sessions, is kept in `~/.local/state/agent-loop`, the same directory as before the rename.

## Config file

Instead of exporting variables in your shell, you can keep per-machine settings in `~/.config/agent-launcher/config.env`. It is optional. If that file does not exist, the old `~/.config/agent-loop/config.env` is read instead. Set `AGENT_LAUNCHER_CONFIG` (or the old `AGENT_LOOP_CONFIG`) to read a different file.

```sh
# ~/.config/agent-launcher/config.env
AGENT_LOOP_GATEWAY_URL=http://127.0.0.1:18790
# Optional: enable headroom ranking from Agentic Spend
AGENT_LOOP_AGENTIC_SPEND_URL=http://127.0.0.1:<port>
```

Rules:

- One `KEY=VALUE` per line. Blank lines and lines starting with `#` are ignored. An `export ` prefix is allowed, and a value may be wrapped in matching single or double quotes. Whitespace around the key and value is trimmed.
- The file is read as data and never executed, so `$(...)` and backticks are not expanded.
- Only `AGENT_LAUNCHER_*`, `AGENT_LOOP_*` and `OTEL_EXPORTER_OTLP_*` keys are used. Other keys are ignored. `AGENT_LAUNCHER_*` is the current name for each setting, and the matching `AGENT_LOOP_*` name still works. When both are set, `AGENT_LAUNCHER_*` wins.
- Variables already set in the real environment win, including ones set to an empty string. So `AGENT_LOOP_AGENTIC_SPEND_URL="" agent-launcher ...` disables Agentic Spend for one run even if the file sets it.
- A line that is not valid is skipped, with a warning on stderr that gives the line number but not the value.

Without the file, the defaults are the local gateway and no Agentic Spend.

## Multiple Claude accounts

`~/.claude` is the default profile. To add another account:

```sh
CLAUDE_CONFIG_DIR=~/.claude-work claude
```

Sign in with the other account when prompted. Use any name after `~/.claude-`. Check each account the same way, with `CLAUDE_CONFIG_DIR=~/.claude-work claude` and then `/status`.

So that shared instructions still load, add this line to `~/.claude-work/CLAUDE.md`:

```
@~/.claude/CLAUDE.md
```

agent-launcher looks at `~/.claude` first and then every `~/.claude-*` directory, sorted by name. A directory counts only when it is signed in. Two directories signed in to the same account are treated as one, and the first one found is kept. Only account metadata is read, never credentials.

Profile labels come from the directory suffix, so `~/.claude-work` is `work` and `~/.claude-secondary` is `secondary`. `~/.claude` is labelled `personal` or `work` when its organisation type is known (`claude_max` and `claude_pro` are personal, `claude_team` and `claude_enterprise` are work), otherwise `default`.

## Headroom routing and failover

The default order is `claude` then `codex` then `opencode`. With `--profile work` it is `claude`, `opencode`, `codex`. The `claude` step expands to one step per signed-in profile, for example:

```
claude[personal] -> claude[work] -> codex -> opencode
```

All Claude profiles are tried before the other CLIs. They are ordered by remaining headroom:

1. When `AGENT_LOOP_AGENTIC_SPEND_URL` is set and reachable, the most recent usage from Agentic Spend is used.
2. Otherwise, or for an account Agentic Spend has no reading for, the local `cc-usage-live` readings under `~/.claude` are used when they are fresh.
3. Accounts with unknown headroom go after accounts with known headroom. Ties keep discovery order.

If Agentic Spend is unreachable the script carries on with the local readings and then discovery order. It never stops because of it.

The `opencode` step calls the gateway tier you pick (default `medium`). The gateway can route that tier to backends such as `gemini-web` and `grok-web`, according to its own config. `--tier` chooses the tier, including `grok` where the gateway offers it. agent-launcher does not call `gemini-web` or `grok-web` directly.

### What counts as a failure

A step fails over when the CLI:

- exits non-zero;
- prints nothing, and makes no session progress, for `--timeout` seconds (900 by default);
- exits zero with an empty answer;
- exits zero but one of its own error lines names a quota, rate limit, auth or upstream failure.

An error line is a line on stderr that starts in the first column with an error label (`ERROR:`, `Error:`, `API Error`, `fatal:`) or with the message itself (`You've hit your usage limit`, `Rate limit exceeded`, `429 Too Many Requests`). Nothing else on stderr is checked. Codex and opencode print tool output and file contents there, so a source file that mentions `localRateLimit` does not fail the step. A short final answer on stdout is still checked for limit and login messages, because `claude -p` reports them there.

## Codex access

One-shot codex runs get full access: no sandbox and no approval prompts. agent-launcher passes `--dangerously-bypass-approvals-and-sandbox` to `codex exec` and `codex exec resume` (checked against codex-cli 0.174.0). In the `workspace-write` sandbox codex cannot bind a loopback port, reach docker or the Kubernetes API, or resolve a git remote, and in a launcher job nobody is there to approve an escalation.

This means codex can read and change anything your user can, the same as the claude step, which runs with `--permission-mode bypassPermissions`. To sandbox codex again, set `AGENT_LAUNCHER_CODEX_SANDBOX=workspace-write` (or `read-only`) in the environment or the config file. Approval prompts stay off in that mode too. Interactive codex sessions (`-i`) are not changed and use your own codex settings.

## Interactive picker

When you start interactive mode by hand, agent-launcher asks what to launch. It appears only when all of these hold:

- interactive mode: `agent-launcher -i`, or `agent-launcher` with no prompt on a terminal;
- stdin and stdout are both terminals;
- none of `--tier`, `--prefer`, `--claude-profile` (or `AGENT_LOOP_CLAUDE_PROFILE`), `--no-picker`, `--advisor`, a prompt (argument, `--prompt` or `--prompt-file`) or a session resume.

One-shot prompts, pipes and scripts never see it. If the terminal cannot be switched to key-by-key input, the picker is skipped and interactive mode starts as usual.

The steps:

1. **Tier.** `medium` is preselected. `low`, `high`, `super-high` and `grok` are offered when the gateway serves them (all are offered when the tier list is not known).
2. **Client.** The first entry is `Auto`, the client agent-launcher would pick, with its headroom, for example `Auto: claude[personal] (85% headroom)` or `(headroom unknown)`. Then each discovered Claude profile as `claude[<label>]`, `codex` (with its 5h and 7d usage when Agentic Spend reports it) and `opencode (gateway)`, which sends the request through the gateway. Choosing a Claude profile is the same as `--claude-profile <label>`: that profile goes first and the others remain as failover. Choosing codex or opencode is the same as `--prefer`.
3. **Model.** Shown only when the client is Claude, or Auto resolves to Claude. `tier default` keeps the usual tier-to-model mapping. The other entries are the Claude CLI aliases `sonnet`, `opus` and `fable`. The choice is passed to claude as `--model` for that session.

The chosen tier, client and model are printed on one line before launch.

Keys: up and down arrows move, Enter selects, `1` to `9` select that entry at once, and `q`, Esc or Ctrl-C cancel (agent-launcher exits with status 130 and launches nothing).

Skip the picker with `--no-picker`, or by giving any of the flags above.

The `claude` command line has no advisor flag. For a planner and reviewer pass use `agent-launcher --advisor "prompt"` (or `agent-launcher advisor "prompt"`). Inside a Claude session, `/model` switches model.

## Everyday commands

```sh
agent-launcher tiers                      # gateway status, tiers, failover order (also: headroom)
agent-launcher                            # on a terminal with no prompt: interactive mode
agent-launcher -i                         # interactive mode, with the picker on a terminal
agent-launcher -i --no-picker             # interactive mode, straight into the first working CLI
agent-launcher "fix the failing test"     # one-shot prompt
agent-launcher --tier high "review"       # choose a gateway tier
agent-launcher --tier grok "summarise"    # a tier that routes to grok, if the gateway has one
agent-launcher --prefer codex "refactor"  # try codex first
agent-launcher --claude-profile work "x"  # try one Claude profile first
agent-launcher advisor "add tests"        # same as --advisor
agent-launcher sessions                   # recent sessions
agent-launcher resume                     # continue the last session
agent-launcher resume NAME "next step"    # continue a named session with a prompt
agent-launcher help                       # short help; --help-all lists every flag
```

`--claude-profile` accepts a profile label, a directory suffix or the directory name (`work`, `secondary`, `.claude-work`). An unknown name stops with an error listing the available labels. If `CLAUDE_CONFIG_DIR` is already set in your environment, it is used as it is and profiles are not expanded.

`--advisor` runs three stages: a plan on the strongest tier, the implementation on `--tier`, and a review on the strongest tier. The plan and a stage journal are written to the working directory.

Sessions carry context across turns and across CLIs. When the next CLI cannot continue the previous one's native session, a rolling handoff of the earlier turns is passed in the prompt. Older sessions made before profile routing resume on `~/.claude`.

## Jobs and finish notices

Every prompt run (one-shot or `--advisor`, not interactive or `--dry-run`) is a job. At the start agent-launcher prints `job <id> status <path>` on stderr, then keeps two private files in `~/.local/share/agent-launcher-jobs/`:

- `<job_id>.json`: `job_id`, `caller`, `bot`, `account`, `prompt` (first 200 characters), `cwd`, `started_at`, `ended_at`, `state` (`running`, `done` or `failed`), `exit_code`, `duration_seconds`, `pid`, `status_path`, `log_path`, `log_tail` (last 20 lines), and `notify` / `notify_error` when a notice was asked for.
- `<job_id>.log`: progress lines and CLI output.

Pass `--caller "<bot name>"` on every run. It is recorded in the job status file, `runs.jsonl` and the finish notice. If it is missing, the `--notify-bot` slug (flag or `AGENT_LAUNCHER_NOTIFY_BOT`) is used, then `AGENT_LAUNCHER_CALLER`. With none of these, agent-launcher warns on stderr, records `unknown` and still runs. A caller of `ciera` or `ciera-*`, however it is set, tries the work Claude account first. `status`, `sessions`, `tiers` and `help` do not need a caller.

```sh
agent-launcher status                                  # recent jobs
agent-launcher status alj-20261229-101500-abc123       # one job
agent-launcher --notify-bot dr-eggbot "echo hello"     # wake a bot when the job ends
agent-launcher --notify-bot dr-eggbot --notify-account work "..."
```

`AGENT_LAUNCHER_NOTIFY_BOT` and `AGENT_LAUNCHER_NOTIFY_ACCOUNT` (default `personal`) do the same as the flags. They are removed from the CLIs' environment, so nested runs do not send their own notices.

When the job ends, including on SIGTERM, SIGINT or SIGHUP, a detached process sends the notice to bot-broker, from and to the notify account, using that account's token in `~/.local/share/bot-broker/tokens.local`. It needs a `<account> -> <account>/broker-router` route. It tries once and retries three times, then records `notify_error`. The job's own exit status is never changed. `notify: "accepted"` means bot-broker took the notice, not that the webhook succeeded; check `broker-ctl jobs` for delivery. SIGKILL cannot be trapped: such a job shows as `lost` and sends nothing.

The broker posts this to the account's Broker Router: `event` `job.created`, `job_id` (the broker's), `from_account`, `to_account`, `target_bot`, `untrusted_origin`, and `data` with `subject` (`launcher job done|failed: <title>`), `body`, `reply_to_bot` and `metadata`. `data.metadata.kind` is `launcher_notice`; `metadata` also carries `launcher_job_id`, `state`, `exit_code`, `duration_seconds`, `caller`, `status_path` and `log_path`. The classification is `public`. Known token and key shapes are redacted from the notice and the job files, but that is a filter, not a guarantee.

## Waiting on another job

Do not ask the model inside a launcher job to wait, poll or sleep for another job, a deploy or CI. The per-provider inactivity timeout (`--timeout`, default 900s) resets only on output or session progress, so a model waiting quietly is treated as stuck after 900s and the job fails over to the next provider or Claude profile.

Do the wait in a shell script and start the launcher when the dependency has finished:

```bash
while agent-launcher status <other_job_id> | grep -q '"state": "running"'; do sleep 30; done
agent-launcher --prefer claude --no-picker --prompt-file /tmp/next-prompt.txt
```

Split work with a wait in the middle into two jobs, and start the second from a wait script like this. For a long command that is silent by design, such as a big build, print progress or pass a larger `--timeout`.

## Running the tests

```sh
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

The tests use a temporary home directory and stub binaries. They do not read your configs or contact real servers.
