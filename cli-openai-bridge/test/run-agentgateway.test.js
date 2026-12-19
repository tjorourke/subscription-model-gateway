// Tests for ../agentgateway/scripts/run-agentgateway.sh and ../gemini-web/gemini-web.sh.
// A stand-in binary replaces agentgateway, and HOME is a scratch directory.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { after, describe, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const REPO = fileURLToPath(new URL('../..', import.meta.url));
const SCRIPT = path.join(REPO, 'agentgateway/scripts/run-agentgateway.sh');
const FULL = path.join(REPO, 'agentgateway/agentgateway.yaml');
const NO_OPENROUTER = path.join(REPO, 'agentgateway/agentgateway.no-openrouter.yaml');
const TMP = mkdtempSync(path.join(tmpdir(), 'run-agentgateway-test-'));
after(() => rmSync(TMP, { recursive: true, force: true }));

// Stand-in for agentgateway: reports its arguments, umask and the two variables.
const FAKE_BIN = path.join(TMP, 'fake-agentgateway');
writeFileSync(
  FAKE_BIN,
  '#!/bin/sh\necho "args=$*"\necho "umask=$(umask)"\necho "licence=[${ENTERPRISE_AGENTGATEWAY_LICENSE_KEY-unset}]"\n' +
    'echo "openrouter=[${OPENROUTER_API_KEY-unset}]"\necho "other=[${OTHER_VAR-unset}]"\n',
  { mode: 0o755 },
);

let homes = 0;
/** Run the script with a fresh HOME. `envFile` is the content of the env file, or a function that creates it. */
function run(envFile, { mode = 0o600, env = {} } = {}) {
  const home = path.join(TMP, `home-${(homes += 1)}`);
  const dir = path.join(home, '.config/agentgateway');
  mkdirSync(dir, { recursive: true });
  const file = path.join(dir, 'env');
  if (typeof envFile === 'function') envFile(file, home);
  else if (typeof envFile === 'string') {
    writeFileSync(file, envFile);
    chmodSync(file, mode);
  }
  const result = spawnSync('bash', [SCRIPT], {
    env: { PATH: process.env.PATH, HOME: home, AGENTGATEWAY_BIN: FAKE_BIN, ...env },
    encoding: 'utf8',
  });
  return { ...result, home, file };
}

describe('run-agentgateway.sh', () => {
  test('parses allowlisted KEY=VALUE lines without executing anything', () => {
    const marker = path.join(TMP, 'executed');
    const result = run(
      [
        '# comment',
        '',
        `$(touch ${marker})`,
        `touch ${marker}`,
        '  ENTERPRISE_AGENTGATEWAY_LICENSE_KEY="licence $(touch ' + marker + ') `id` $HOME"  ',
        "OPENROUTER_API_KEY='sk-or-test=abc'",
        'OTHER_VAR=should-be-ignored',
        'PATH=/nonexistent',
        'not a key value line',
      ].join('\n'),
    );
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, new RegExp(`licence=\\[licence \\$\\(touch ${marker.replace(/[/.]/g, '\\$&')}\\) \`id\` \\$HOME\\]`));
    assert.match(result.stdout, /openrouter=\[sk-or-test=abc\]/);
    assert.match(result.stdout, /other=\[unset\]/);
    assert.equal(existsSync(marker), false, 'nothing from the env file may be executed');
    assert.equal(result.stderr, '');
  });

  test('unquoted values, CRLF and a missing final newline are accepted', () => {
    const result = run('ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=abc123\r\nOPENROUTER_API_KEY=xyz');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /licence=\[abc123\]/);
    assert.match(result.stdout, /openrouter=\[xyz\]/);
  });

  test('without an OpenRouter key: the no-openrouter config, and no placeholder key is exported', () => {
    for (const content of ['ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=abc\n', 'OPENROUTER_API_KEY=\n', 'OPENROUTER_API_KEY=""\n', undefined]) {
      const result = run(content);
      assert.equal(result.status, 0, result.stderr);
      assert.match(result.stdout, /openrouter=\[unset\]/);
      assert.doesNotMatch(result.stdout, /placeholder/);
      assert.ok(result.stdout.includes(`args=-f ${NO_OPENROUTER}\n`), result.stdout);
    }
    // The same when an empty key is inherited from the environment.
    const inherited = run(undefined, { env: { OPENROUTER_API_KEY: '' } });
    assert.match(inherited.stdout, /openrouter=\[unset\]/);
    assert.ok(inherited.stdout.includes(`args=-f ${NO_OPENROUTER}\n`), inherited.stdout);
  });

  test('with an OpenRouter key: agentgateway.yaml', () => {
    const result = run('OPENROUTER_API_KEY=sk-or-test\n');
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /openrouter=\[sk-or-test\]/);
    assert.ok(result.stdout.includes(`args=-f ${FULL}\n`), result.stdout);
  });

  test('AGENTGATEWAY_CONFIG wins, with or without an OpenRouter key', () => {
    for (const content of [undefined, 'OPENROUTER_API_KEY=sk-or-test\n']) {
      const result = run(content, { env: { AGENTGATEWAY_CONFIG: '/some/other.yaml' } });
      assert.equal(result.status, 0, result.stderr);
      assert.ok(result.stdout.includes('args=-f /some/other.yaml\n'), result.stdout);
      assert.doesNotMatch(result.stdout, /placeholder/);
    }
  });

  test('sets umask 077', () => {
    const result = run(undefined);
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /umask=0?077\n/);
  });

  test('refuses a symlinked env file, naming the file but not its contents', () => {
    const result = run((file, home) => {
      const real = path.join(home, 'real-env');
      writeFileSync(real, 'ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=secret-value\n', { mode: 0o600 });
      symlinkSync(real, file);
    });
    assert.notEqual(result.status, 0);
    assert.ok(result.stderr.includes(result.file));
    assert.match(result.stderr, /symbolic link/);
    assert.doesNotMatch(result.stdout + result.stderr, /secret-value/);
    assert.equal(result.stdout, '', 'agentgateway must not be started');
  });

  test('refuses an env file that group or others can access', () => {
    for (const mode of [0o644, 0o640, 0o604, 0o660]) {
      const result = run('ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=secret-value\n', { mode });
      assert.notEqual(result.status, 0, mode.toString(8));
      assert.ok(result.stderr.includes(result.file));
      assert.doesNotMatch(result.stdout + result.stderr, /secret-value/);
      assert.equal(result.stdout, '');
    }
    assert.equal(run('ENTERPRISE_AGENTGATEWAY_LICENSE_KEY=x\n', { mode: 0o400 }).status, 0);
  });
});

describe('agentgateway configs', () => {
  const code = (file) => readFileSync(file, 'utf8').split('\n').map((line) => line.replace(/#.*$/, '')).join('\n');
  const LOCAL_MODELS = ['gemini-carbon', 'gemini-neon', 'gemini-hydrogen', 'claude-opus', 'claude-sonnet', 'claude-fable', 'codex-astra'];
  const CATALOG = path.join(REPO, 'agentgateway/costs-local-zero.json');

  test('agentgateway.no-openrouter.yaml is in sync with agentgateway.yaml', () => {
    const result = spawnSync(process.execPath, [path.join(REPO, 'agentgateway/scripts/generate-no-openrouter.mjs'), '--check'], { encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
  });

  test('the no-openrouter config has no OpenRouter model, target or key, and keeps the local ones', () => {
    const text = code(NO_OPENROUTER);
    assert.doesNotMatch(text, /openrouter/i);
    for (const name of ['or-high', 'or-medium', 'or-low', 'image', 'grok']) {
      assert.doesNotMatch(text, new RegExp(`:\\s*${name}\\s*$`, 'm'), name);
    }
    for (const name of LOCAL_MODELS) assert.match(text, new RegExp(`- name: ${name}$`, 'm'), name);
    for (const tier of ['high', 'medium', 'low']) assert.match(text, new RegExp(`- name: ${tier}$`, 'm'), tier);
    assert.equal(text.match(/- model: /g).length, 9, 'three local targets per tier');
    // The full config still has them.
    assert.match(code(FULL), /provider: openrouter/);
    assert.equal(code(FULL).match(/- model: /g).length, 12);
  });

  test('every eviction lasts as long as requestTimeout (600s)', () => {
    for (const file of [FULL, NO_OPENROUTER]) {
      const text = code(file);
      assert.match(text, /requestTimeout: 600s/);
      const durations = text.match(/duration: \S+/g);
      assert.ok(durations.length >= 7);
      for (const duration of durations) assert.equal(duration, 'duration: 600s');
    }
  });

  test('both configs load the zero-cost overlay for the local models', () => {
    for (const file of [FULL, NO_OPENROUTER]) {
      assert.match(code(file), new RegExp(`modelCatalog:\\n\\s+- file: ${CATALOG}\\n`));
    }
    const catalog = JSON.parse(readFileSync(CATALOG, 'utf8'));
    assert.equal(Object.hasOwn(catalog, 'metadata'), false, 'an overlay has no metadata');
    assert.deepEqual(Object.keys(catalog.providers), ['custom']);
    assert.deepEqual(Object.keys(catalog.providers.custom.models).sort(), [...LOCAL_MODELS].sort());
    for (const model of Object.values(catalog.providers.custom.models)) {
      assert.deepEqual(model, { rates: { input: '0', output: '0' } });
    }
  });
});

describe('gemini-web.sh', () => {
  test('runs the gemini-web.js of its own checkout, also through a symlink', () => {
    const link = path.join(TMP, 'gemini-web');
    symlinkSync(path.join(REPO, 'gemini-web/gemini-web.sh'), link);
    // A stand-in "node" that prints the script it was asked to run.
    const bin = path.join(TMP, 'bin');
    mkdirSync(bin);
    writeFileSync(path.join(bin, 'node'), '#!/bin/sh\necho "$@"\n', { mode: 0o755 });
    for (const launcher of [path.join(REPO, 'gemini-web/gemini-web.sh'), link]) {
      const result = spawnSync(launcher, ['--version'], {
        env: { PATH: `${bin}:/usr/bin:/bin` }, cwd: TMP, encoding: 'utf8',
      });
      assert.equal(result.status, 0, result.stderr);
      assert.equal(result.stdout, `${path.join(REPO, 'gemini-web/bin/gemini-web.js')} --version\n`);
    }
  });
});
