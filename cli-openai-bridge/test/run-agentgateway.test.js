// Tests for ../agentgateway/scripts/run-agentgateway.sh, ../gemini-web/gemini-web.sh and
// ../grok-web/grok-web.sh.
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
  const CLAUDE_PROFILE_MODELS = ['claude-primary-opus', 'claude-primary-sonnet', 'claude-secondary-opus', 'claude-secondary-sonnet'];
  const LOCAL_MODELS = [
    'gemini-carbon', 'gemini-neon', 'gemini-hydrogen', 'claude-opus', 'claude-sonnet', 'claude-fable', ...CLAUDE_PROFILE_MODELS,
    'codex-astra', 'grok-web-expert', 'grok-web-fast',
  ];
  const CATALOG = path.join(REPO, 'agentgateway/costs-local-zero.json');
  /** The failover targets (or their priorities) of a virtual model, in file order. */
  const block = (file, name) => {
    const match = new RegExp(`^ {4}- name: ${name}\\n {6}routing:\\n {8}failover:\\n {10}targets:\\n((?: {12,}\\S.*\\n?)+)`, 'm').exec(code(file));
    assert.ok(match, `virtual model ${name} in ${path.basename(file)}`);
    return match[1];
  };
  const targets = (file, name) => [...block(file, name).matchAll(/- model: (\S+)/g)].map((match) => match[1]);
  const priorities = (file, name) => [...block(file, name).matchAll(/priority: (\d+)/g)].map((match) => Number(match[1]));

  test('agentgateway.no-openrouter.yaml is in sync with agentgateway.yaml', () => {
    const result = spawnSync(process.execPath, [path.join(REPO, 'agentgateway/scripts/generate-no-openrouter.mjs'), '--check'], { encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
  });

  test('the no-openrouter config has no OpenRouter model, target or key, and keeps the local ones', () => {
    const text = code(NO_OPENROUTER);
    assert.doesNotMatch(text, /openrouter/i);
    for (const name of ['or-high', 'or-medium', 'or-low', 'or-grok', 'image']) {
      assert.doesNotMatch(text, new RegExp(`:\\s*${name}\\s*$`, 'm'), name);
    }
    for (const name of LOCAL_MODELS) assert.match(text, new RegExp(`- name: ${name}$`, 'm'), name);
    for (const tier of ['high', 'medium', 'low', 'grok']) assert.match(text, new RegExp(`- name: ${tier}$`, 'm'), tier);
    assert.equal(text.match(/- model: /g).length, 16, 'five local targets per tier, one for grok');
    // grok-web stays: last in every tier, and the only target of the grok alias.
    assert.deepEqual(targets(NO_OPENROUTER, 'high'), ['gemini-carbon', 'claude-primary-opus', 'claude-secondary-opus', 'codex-astra', 'grok-web-expert']);
    assert.deepEqual(targets(NO_OPENROUTER, 'medium'), ['gemini-neon', 'claude-primary-sonnet', 'claude-secondary-sonnet', 'codex-astra', 'grok-web-expert']);
    assert.deepEqual(targets(NO_OPENROUTER, 'low'), ['gemini-hydrogen', 'claude-primary-sonnet', 'claude-secondary-sonnet', 'codex-astra', 'grok-web-expert']);
    assert.deepEqual(targets(NO_OPENROUTER, 'grok'), ['grok-web-expert']);
    for (const tier of ['high', 'medium', 'low']) assert.deepEqual(priorities(NO_OPENROUTER, tier), [0, 1, 2, 3, 5], tier);
    // The full config still has them.
    assert.match(code(FULL), /provider: openrouter/);
    assert.equal(code(FULL).match(/- model: /g).length, 20);
  });

  test('full config: grok-web is the last target of every tier, and grok is a virtual model', () => {
    assert.deepEqual(targets(FULL, 'high'), ['gemini-carbon', 'claude-primary-opus', 'claude-secondary-opus', 'codex-astra', 'or-high', 'grok-web-expert']);
    assert.deepEqual(targets(FULL, 'medium'), ['gemini-neon', 'claude-primary-sonnet', 'claude-secondary-sonnet', 'codex-astra', 'or-medium', 'grok-web-expert']);
    assert.deepEqual(targets(FULL, 'low'), ['gemini-hydrogen', 'claude-primary-sonnet', 'claude-secondary-sonnet', 'codex-astra', 'or-low', 'grok-web-expert']);
    // The unprofiled claude-* models are not in any tier.
    for (const tier of ['high', 'medium', 'low', 'grok']) {
      for (const name of ['claude-opus', 'claude-sonnet', 'claude-fable']) assert.ok(!targets(FULL, tier).includes(name), `${tier} ${name}`);
    }
    assert.deepEqual(targets(FULL, 'grok'), ['grok-web-expert', 'or-grok']);
    const text = code(FULL);
    for (const tier of ['high', 'medium', 'low']) {
      assert.deepEqual(priorities(FULL, tier), [0, 1, 2, 3, 4, 5], tier);
    }
    assert.deepEqual(priorities(FULL, 'grok'), [0, 1]);
    // No name is used twice across models and virtual models.
    const names = [...text.matchAll(/^ {4}- name: (\S+)$/gm)].map((match) => match[1]);
    assert.equal(new Set(names).size, names.length, names.join(' '));
    assert.match(text, /- name: or-grok\n\s+visibility: internal\n\s+provider: openrouter\n\s+params:\n\s+model: x-ai\/grok-4\.7\n/);
    for (const name of ['grok-web-expert', 'grok-web-fast']) {
      assert.match(text, new RegExp(`- name: ${name}\\n\\s+visibility: internal\\n[^]*?model: ${name}\\n\\s+baseUrl: http://127\\.0\\.0\\.1:18780/grok/v1\\n`));
    }
    // Each Claude profile model points at its bridge profile path, with the tier's Claude model.
    for (const [name, model, profile] of [
      ['claude-primary-opus', 'claude-opus', 'primary'], ['claude-primary-sonnet', 'claude-sonnet', 'primary'],
      ['claude-secondary-opus', 'claude-opus', 'secondary'], ['claude-secondary-sonnet', 'claude-sonnet', 'secondary'],
    ]) {
      assert.match(text, new RegExp(`- name: ${name}\\n\\s+visibility: internal\\n[^]*?model: ${model}\\n\\s+baseUrl: http://127\\.0\\.0\\.1:18780/claude/${profile}/v1\\n`), name);
    }
    // Two attempts per priority for a cold cascade through all six.
    const attempts = Number(/retry:\n\s+attempts: (\d+)/.exec(text)[1]);
    assert.ok(attempts + 1 >= 6 * 2, `retry.attempts is ${attempts}`);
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

describe('gemini-web.sh and grok-web.sh', () => {
  // A stand-in "node" that prints the script it was asked to run.
  const bin = path.join(TMP, 'bin');
  mkdirSync(bin);
  writeFileSync(path.join(bin, 'node'), '#!/bin/sh\necho "$@"\n', { mode: 0o755 });

  for (const name of ['gemini-web', 'grok-web']) {
    test(`${name}.sh runs the ${name}.js of its own checkout, also through a symlink`, () => {
      const link = path.join(TMP, name);
      symlinkSync(path.join(REPO, `${name}/${name}.sh`), link);
      for (const launcher of [path.join(REPO, `${name}/${name}.sh`), link]) {
        const result = spawnSync(launcher, ['--version'], {
          env: { PATH: `${bin}:/usr/bin:/bin` }, cwd: TMP, encoding: 'utf8',
        });
        assert.equal(result.status, 0, result.stderr);
        assert.equal(result.stdout, `${path.join(REPO, `${name}/bin/${name}.js`)} --version\n`);
      }
    });
  }

  test('the bridge LaunchAgent points GEMINI_WEB_BIN and GROK_WEB_BIN at the launchers in this repository', () => {
    const plist = readFileSync(path.join(REPO, 'launchd/com.tomorourke.cli-openai-bridge.plist'), 'utf8');
    for (const [key, name] of [['GEMINI_WEB_BIN', 'gemini-web'], ['GROK_WEB_BIN', 'grok-web']]) {
      assert.match(plist, new RegExp(`<key>${key}</key>\\s*<string>/Users/tomorourke/code/cli-model-gateway/${name}/${name}\\.sh</string>`));
    }
  });
});
