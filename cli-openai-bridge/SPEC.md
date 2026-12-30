# cli-openai-bridge specification (Stage 1)

Build a small OpenAI-compatible HTTP bridge in Node.js >= 20 using ONLY the Node standard library (no npm dependencies). It runs each request through a local CLI (gemini-web, claude, codex) and returns OpenAI-format JSON. Target host: macOS arm64 (Mac mini), also tested on this Mac.

## Server
- Listen on 127.0.0.1 only. Port from env BRIDGE_PORT, default 18780. Host from BRIDGE_HOST, default 127.0.0.1 (refuse to bind non-loopback unless BRIDGE_ALLOW_NONLOOPBACK=1).
- GET /healthz -> 200 {"status":"ok","models":[...]}
- GET /v1/models and GET /<provider>/v1/models -> OpenAI list: {"object":"list","data":[{"id":"<model>","object":"model","created":<unix>,"owned_by":"cli-openai-bridge"}]}
- POST /v1/chat/completions and POST /<provider>/v1/chat/completions where <provider> is gemini, claude or codex.
- Unknown path -> 404 OpenAI error JSON. Invalid JSON -> 400. Missing/empty messages -> 400. Unknown model -> 404 with error code "model_not_found".

## Model mapping (model names are case-insensitive)
- gemini-carbon -> gemini-web --model carbon --json
- gemini-neon -> gemini-web --model neon --json
- gemini-hydrogen -> gemini-web --model hydrogen --json
- claude-opus -> claude -p --model opus --output-format json
- claude-sonnet -> claude -p --model sonnet --output-format json
- claude-fable -> claude -p --model fable --output-format json
- codex-astra -> codex exec --skip-git-repo-check --ephemeral -s read-only -m gpt-6.3-astra -o <tmpfile> -   (read the final message from the tmpfile; delete it afterwards)
- Tier aliases handled by the bridge too (so it works standalone): high -> gemini-carbon, medium -> gemini-neon, low -> gemini-hydrogen. (Failover between vendors is done by agentgateway in front, not by the bridge.)
- If the request arrives on /gemini/..., /claude/... or /codex/... and the model is missing or is a tier alias or "*", pick that provider's default for the tier if a tier alias was given, otherwise that provider's default (gemini: gemini-neon, claude: claude-sonnet, codex: codex-astra). If a provider path is used with a model of a different provider, return 400.
- Binary paths: env GEMINI_WEB_BIN (default "gemini-web"), CLAUDE_BIN (default "claude"), CODEX_BIN (default "codex"). Resolve via PATH.

## Prompt construction
- Convert OpenAI messages to one plain-text prompt: system/developer messages first as instructions, then each message labelled by role (System:, User:, Assistant:), separated by blank lines. Content may be a string or an array of parts; use the text parts only.
- Pass the prompt on stdin (all three CLIs read stdin), never as a shell argument. Use child_process.spawn WITHOUT a shell.
- Run each CLI in an empty temporary working directory so it does not read project files.
- For claude, disable tools if possible: check "claude --help" on this Mac and, if "--tools" accepts "" to disable built-in tools, pass --tools "". Also pass --no-session-persistence if present. Do not use any flag that you have not confirmed in --help.

## Output parsing
- gemini-web --json prints JSON {prompt, model, response, durationMs, timestamp}: use "response".
- claude --output-format json prints a JSON result object: use the "result" field; if "is_error" is true treat as an error.
- codex: read the -o tmpfile.
- Response JSON (OpenAI chat.completion): {"id":"chatcmpl-<random>","object":"chat.completion","created":<unix>,"model":"<requested model>","choices":[{"index":0,"message":{"role":"assistant","content":"<text>"},"finish_reason":"stop"}],"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}. If the CLI JSON includes token usage, map it; otherwise zeros.
- stream: true -> respond with Content-Type text/event-stream and send ONE chunk "data: {chat.completion.chunk with delta.content = full text}\n\n", then a final chunk with empty delta and finish_reason "stop", then "data: [DONE]\n\n". Errors before the CLI finishes must be returned as normal non-200 JSON, not SSE.

## Error mapping (important: agentgateway in front fails over on 429 and 5xx)
Return OpenAI error JSON {"error":{"message":"...","type":"...","code":"..."}} with:
- 429 when the CLI reports rate limit / quota / usage limit / limit reached / "resource exhausted" / too many requests (match case-insensitively in stderr/stdout/JSON error).
- 503 when not signed in / not logged in / auth failure / CLI binary missing (ENOENT) / timeout / browser launch failure / any other CLI failure.
- gemini-web exit codes: 0 ok, 1 error, 2 usage error, 3 not signed in, 4 timed out. Exit 3 or 4 -> 503 unless output shows a rate limit.
- Per-request timeout env BRIDGE_TIMEOUT_MS default 300000; kill the child on timeout and return 503.
- Never include secrets, tokens or environment dumps in responses or logs. Log one line per request: time, path, model, status, durationMs.

## Optional local caps (off by default)
- Env BRIDGE_CAPS e.g. "gemini-carbon=10/5h,gemini-neon=30/5h,gemini-hydrogen=100/5h". Sliding window per model, in memory. When exceeded return 429 without calling the CLI. Persist nothing.

## Concurrency
- gemini-web drives one browser profile; serialise gemini-web calls (queue, one at a time). claude and codex may run concurrently (limit env BRIDGE_MAX_CONCURRENT default 4).

## Tests
- Use node:test and node:assert. Inject a fake runner (dependency injection or env BRIDGE_FAKE_RUNNER pointing at a test fixture script) so tests never call real CLIs.
- Cover: /healthz; /v1/models lists all models; /gemini/v1/models; successful chat completion for each provider; provider path routing; tier alias mapping; stream: true SSE format ending in [DONE]; 429 mapping for rate-limit output; 503 mapping for not-signed-in (exit 3), timeout (exit 4), missing binary; 400 invalid JSON; 404 unknown model and unknown path; caps returning 429 when enabled.
- package.json scripts: "start": "node src/server.js", "test": "node --test".
- Add a short README.md: what it does, env vars, endpoints, model names, how to run tests. UK English, no em-dashes.

## Process
- Create files under ~/code/cli-openai-bridge. Initialise git there (git init) and commit when tests pass. Do not push anywhere.
- Run npm test and fix until all tests pass. Print the final test summary (tests/pass/fail) at the end.

