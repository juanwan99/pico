import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { copy, expectFailedLoads, failDelete, tabs } from './p-workbench-projects-live.mjs';

const script = fileURLToPath(new URL('./p-workbench-projects-live.mjs', import.meta.url));
const read = file => readFileSync(new URL('../../' + file, import.meta.url), 'utf8');
const projects = file => read('apps/librechat/client/src/components/Projects/' + file);

test('help works offline, a missing password or non-drill teacher stops before the browser', () => {
  const cli = (args, env = {}) => spawnSync(process.execPath, [script, ...args], { encoding: 'utf8', env });
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /p-workbench-projects-live\.mjs --base-url.*--edu-login.*--edu-school.*--out/);
  const args = login => ['--base-url', 'https://invalid.example', '--edu-login', login,
    '--edu-school', DRILL_SCHOOL_ID];
  for (const [login, env, error] of [['drill.t701', {}, /ACCEPT_PASSWORD_DRILL_T701/],
    ['teacher', { EDU_ACCEPT_PASSWORD: 'private-value' }, /演练校/]]) {
    const result = cli(args(login), env);
    assert.equal(result.status, 1);
    assert.match(result.stderr, error);
    assert.doesNotMatch(result.stderr + result.stdout, /private-value/);
  }
});

test('daily and manual entries use the same drill command', () => {
  const daily = read('scripts/acceptance-daily.txt').split('\n');
  const lines = daily.filter(line => line.startsWith('p-workbench-projects-live · '));
  assert.equal(lines.length, 1);
  const [name, card, command] = lines[0].split(' · ');
  assert.equal(card, '#1684');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('tab labels, empty states and copy match the product source', () => {
  const zh = JSON.parse(read('apps/librechat/client/src/locales/pico/zh-Hans.upstream-backfill.json'));
  assert.deepEqual([zh.com_ui_project_not_found, zh.com_ui_no_projects, zh.com_ui_search_projects],
    [copy.notFound, copy.noProjects, copy.search]);
  const pins = {
    'PicoProjectWorkspace.tsx': [...Object.entries(tabs).flatMap(([id, [label, ...texts]]) =>
      [`{ id: '${id}', label: '${label}' }`, ...texts]), copy.why, copy.back, "localize('com_ui_project_not_found')"],
    'PicoProjectDeleteAction.tsx': [copy.confirm, copy.cancel, 'aria-label={`删除项目 ${projectName}`}', 'role="alert"'],
    'ProjectsView.tsx': ['aria-label={`打开项目 ${project.name}`}', 'data-testid="projects-view"',
      "localize('com_ui_no_projects')", "placeholder={localize('com_ui_search_projects')}"],
  };
  for (const [file, texts] of Object.entries(pins)) {
    const source = projects(file);
    for (const text of texts) assert.ok(source.includes(text), file + ' ' + text);
  }
});

const message = (url, text) => ({ type: () => 'error', text: () => text, location: () => ({ url }) });
const failed = status => `Failed to load resource: the server responded with a status of ${status} ()`;
const url = 'https://example.invalid/api/projects/p1';

// Same as runLive: every console error counts against the run.
function fakePage() {
  const page = new EventEmitter();
  const errors = ['earlier'];
  page.on('console', msg => msg.type() === 'error' && errors.push('console'));
  return { page, errors };
}

test('only the failed loads of the expected URL and status are discounted', async () => {
  const { page, errors } = fakePage();
  await expectFailedLoads(page, errors, url, 404, async () => {
    for (let i = 0; i < 4; i++) page.emit('console', message(url, failed(404)));
  });
  assert.deepEqual(errors, ['earlier']);
  assert.equal(page.listenerCount('console'), 1);
});

test('missing, mismatched or extra errors fail and stay counted against the run', async () => {
  const cases = [
    [],
    [message(url, failed(500))],
    [message(url + '0', failed(404))],
    [message(url, failed(404)), message('https://example.invalid/app.js', 'TypeError: boom')],
  ];
  for (const messages of cases) {
    const { page, errors } = fakePage();
    await assert.rejects(expectFailedLoads(page, errors, url, 404, async () => {
      for (const msg of messages) page.emit('console', msg);
    }), JSON.stringify(messages.map(msg => msg.text())));
    assert.equal(errors.length, 1 + messages.length);
    assert.equal(page.listenerCount('console'), 1);
  }
  const { page, errors } = fakePage();
  await assert.rejects(expectFailedLoads(page, errors, url, 404, () => Promise.reject(Error('timeout'))), /timeout/);
  assert.equal(page.listenerCount('console'), 1);
});

test('the injected failure answers only the DELETE, everything else goes to the server', async () => {
  const calls = [];
  const route = method => ({
    request: () => ({ method: () => method }),
    fulfill: async options => calls.push(['fulfill', method, options.status]),
    fallback: async () => calls.push(['fallback', method]),
  });
  for (const method of ['GET', 'PATCH', 'DELETE']) await failDelete(route(method));
  assert.deepEqual(calls, [['fallback', 'GET'], ['fallback', 'PATCH'], ['fulfill', 'DELETE', 500]]);
});
