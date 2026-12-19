#!/usr/bin/env node
// Fake gemini-web / claude / codex / grok-web for tests. It works out which CLI it is
// standing in for from its arguments (grok-web, whose arguments look like gemini-web's,
// is started through fake-grok-web.js), and the prompt on stdin may contain a
// [[fake:<scenario>]] directive to select a failure mode.

import { spawn } from 'node:child_process';
import { readdirSync, writeFileSync } from 'node:fs';

const args = process.argv.slice(2);
const provider = args[0] === 'exec' ? 'codex' : args.includes('-p') ? 'claude' : process.env.FAKE_CLI_PROVIDER === 'grok' ? 'grok' : 'gemini';
const start = Date.now();

let prompt = '';
process.stdin.setEncoding('utf8');
for await (const chunk of process.stdin) prompt += chunk;

const scenario = /\[\[fake:([\w-]+)\]\]/.exec(prompt)?.[1] ?? 'ok';
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const fail = (code, message) => {
  process.stderr.write(`${message}\n`);
  process.exit(code);
};
// grok-web --json: an error is one JSON object on stdout, nothing on stderr.
const failJson = (code, error, reason) => {
  process.stdout.write(`${JSON.stringify({ ok: false, error, reason })}\n`, () => process.exit(code));
};

// Start a descendant that shares our stdio and ignores SIGTERM, and record both
// PIDs in the file named by a [[pidfile:<path>]] directive.
const spawnTree = () => {
  const grandchild = spawn(process.execPath, ['-e', "process.on('SIGTERM', () => {}); setInterval(() => {}, 1000);"], {
    stdio: 'inherit',
  });
  grandchild.unref();
  const pidFile = /\[\[pidfile:([^\]]+)\]\]/.exec(prompt)?.[1];
  if (pidFile) writeFileSync(pidFile, JSON.stringify({ pid: process.pid, grandchild: grandchild.pid }));
};

let reportedModel = null;
// What goes into "activeMode": undefined means the same as "model".
let activeMode;
let legacy = false; // an older gemini-web without "activeMode"

switch (scenario) {
  case 'stderr-429':
    fail(1, 'Error: request failed with status 429');
    break;
  case 'stdout-ratelimit-crash':
    process.stdout.write('The answer discussed rate limit and quota handling.\n');
    fail(1, 'Error: failed to launch browser');
    break;
  case 'wrong-model':
    reportedModel = args.includes('carbon') ? 'Gemini 4 Hydrogen' : 'Gemini 4 Carbon';
    break;
  case 'active-null':
    // The page label could not be read: "model" falls back to the requested name.
    activeMode = null;
    break;
  case 'active-wrong':
    activeMode = args.includes('carbon') ? 'Gemini 4 Hydrogen' : 'Gemini 4 Carbon';
    break;
  case 'legacy':
    legacy = true;
    break;
  case 'legacy-wrong-model':
    legacy = true;
    reportedModel = args.includes('carbon') ? 'Gemini 4 Hydrogen' : 'Gemini 4 Carbon';
    break;
  case 'label-enterprise':
    reportedModel = { carbon: 'Gemini 4 Carbon', neon: 'Gemini 4 Neon', hydrogen: 'Gemini 4 Hydrogen' }[args[1]];
    break;
  case 'label-consumer':
    reportedModel = { carbon: 'Pro', neon: 'Thinking', hydrogen: 'Fast' }[args[1]];
    break;
  case 'flood': {
    const block = Buffer.alloc(1024 * 1024, 'x');
    for (let i = 0; i < 9; i += 1) await new Promise((resolve) => process.stdout.write(block, resolve));
    await sleep(60_000);
    break;
  }
  case 'tree-hang':
    spawnTree();
    await sleep(60_000);
    break;
  case 'tree-exit':
    spawnTree();
    break;
  case 'ratelimit':
    fail(1, 'Error: You have hit your usage limit. Try again later.');
    break;
  case 'resource-exhausted':
    fail(1, 'Error: 8 RESOURCE_EXHAUSTED');
    break;
  case 'notsignedin':
    fail(3, 'Not signed in. Run: gemini-web login');
    break;
  case 'timeout4':
    fail(4, 'Timed out waiting for the reply');
    break;
  case 'exit3-quota':
    fail(3, 'Daily quota exceeded for this account');
    break;
  case 'crash':
    fail(1, 'Error: failed to launch browser');
    break;
  case 'hang':
    await sleep(60_000);
    break;
  case 'badjson':
    process.stdout.write('this is not json\n');
    process.exit(0);
    break;
  case 'claude-not-logged-in':
    process.stdout.write(JSON.stringify({ type: 'result', is_error: true, result: 'Not logged in · Please run /login' }));
    process.exit(1);
    break;
  case 'claude-limit':
    process.stdout.write(JSON.stringify({ type: 'result', is_error: true, result: 'Claude usage limit reached' }));
    process.exit(0);
    break;
  case 'slow':
    await sleep(250);
    break;
  case 'grok-relogin':
    failJson(41, 'relogin_required', 'cloudflare_challenge');
    await sleep(60_000);
    break;
  case 'grok-relogin-exit-only':
    // Without --json semantics: only the exit code says so.
    fail(41, "grok-web: Re-login required (signed_out): not signed in to grok.com. Run 'grok-web login'.");
    break;
  case 'grok-relogin-json-only':
    failJson(1, 'relogin_required', 'signed_out');
    await sleep(60_000);
    break;
  case 'grok-timeout':
    failJson(4, 'timeout', 'reply_timeout');
    await sleep(60_000);
    break;
  case 'grok-error':
    failJson(1, 'error', 'browser closed unexpectedly');
    await sleep(60_000);
    break;
  case 'grok-error-exit0':
    failJson(0, 'error', 'something odd');
    await sleep(60_000);
    break;
  case 'grok-not-ok':
    process.stdout.write(JSON.stringify({ response: 'no ok flag', model: args[1] }));
    process.exit(0);
    break;
  case 'grok-wrong-model':
    reportedModel = args.includes('Expert') ? 'Fast' : 'Expert';
    break;
  case 'grok-label':
    reportedModel = `Grok 4 ${args[1]}`;
    break;
  default:
    break;
}

// Success: the reply is a JSON description of how the fake was invoked.
const outIndex = args.indexOf('-o');
const info = JSON.stringify({
  provider,
  args,
  cwd: process.cwd(),
  cwdEntries: readdirSync(process.cwd()),
  outFile: outIndex >= 0 ? args[outIndex + 1] : null,
  prompt,
  start,
  end: Date.now(),
});

if (provider === 'gemini') {
  const model = reportedModel ?? args[args.indexOf('--model') + 1];
  process.stdout.write(
    JSON.stringify({
      prompt,
      model,
      ...(legacy ? {} : { activeMode: activeMode === undefined ? model : activeMode }),
      response: info,
      durationMs: Date.now() - start,
      timestamp: new Date().toISOString(),
    }),
  );
} else if (provider === 'grok') {
  process.stdout.write(
    `${JSON.stringify({ ok: true, response: info, model: reportedModel ?? args[args.indexOf('--model') + 1], durationMs: Date.now() - start })}\n`,
  );
} else if (provider === 'claude') {
  process.stdout.write(
    JSON.stringify({
      type: 'result',
      subtype: 'success',
      is_error: false,
      result: info,
      usage: { input_tokens: 11, cache_read_input_tokens: 2, output_tokens: 7 },
    }),
  );
} else {
  process.stdout.write('codex session noise that must be ignored\n');
  writeFileSync(args[outIndex + 1], `${info}\n`);
}
