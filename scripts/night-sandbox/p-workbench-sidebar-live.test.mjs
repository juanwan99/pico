import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { DRILL_SCHOOL_ID } from '../pico_deep_eval_browser_lib.mjs';
import { loadPlaywright } from './lib.mjs';
import { prepareCleanupWith, runChecks } from './p-workbench-ui-live.mjs';
import {
  checkRows, createdProjectId, createProjects, deleteProjects, departmentWords, directories, emptyAndUnmountChecks,
  prepareSidebar, projectRows, runSidebarChecks, syncFailure, unmount,
} from './p-workbench-sidebar-live.mjs';

const script = new URL('./p-workbench-sidebar-live.mjs', import.meta.url);
const base = 'https://example.invalid';
const cli = (args, env = {}) => spawnSync(process.execPath, [fileURLToPath(script), ...args], {
  encoding: 'utf8', env,
});

test('live entry uses drill-only options and never prints the password', () => {
  const help = cli(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /--base-url.*--edu-login.*--edu-school.*--out/);
  const args = (login, school) => ['--base-url', base, '--edu-login', login, '--edu-school', school];
  const missing = cli(args('drill.t701', DRILL_SCHOOL_ID));
  assert.equal(missing.status, 1);
  assert.match(missing.stderr, /ACCEPT_PASSWORD_DRILL_T701/);
  for (const bad of [args('teacher', DRILL_SCHOOL_ID), args('drill.t701', 'other')]) {
    const result = cli(bad, { EDU_ACCEPT_PASSWORD: 'private-value' });
    assert.equal(result.status, 1);
    assert.match(result.stderr, /演练校/);
    assert.doesNotMatch(result.stdout + result.stderr, /private-value/);
  }
});

test('daily and manual entries use the same drill command', () => {
  const read = file => readFileSync(new URL(file, import.meta.url), 'utf8');
  const daily = read('../acceptance-daily.txt').split('\n');
  const commands = daily.filter(line => line.startsWith('p-workbench-sidebar-live · '));
  assert.equal(commands.length, 1);
  const [name, card, command] = commands[0].split(' · ');
  assert.equal(card, '#1685');
  assert.equal(command, daily.find(line => line.startsWith('p-workbench-ui-live · '))
    .split(' · ')[2].replace('p-workbench-ui-live', name));
  assert.ok(read('../../docs/ACCEPTANCE-DAILY.md').includes(command.replace(' --out /out', '')));
});

test('cleanup uses only matching creation receipts and tries both deletes after failure', async () => {
  const ids = new Set();
  const add = (status, name, _id) => ids.add(createdProjectId('mine', status, { name, _id }));
  assert.throws(() => add(200, 'mine', 'from-list'));
  assert.throws(() => add(201, 'old', 'existing'));
  assert.throws(() => add(201, 'mine', undefined));
  const deleted = [];
  const request = { async delete(url) {
    deleted.push(url);
    return { ok: () => !url.endsWith('/first'), json: () => ({ deletedCount: 1 }) };
  } };
  await deleteProjects(request, base, {}, ids);
  assert.deepEqual(deleted, []);
  add(201, 'mine', 'first');
  add(201, 'mine', 'second');
  await assert.rejects(deleteProjects(request, base, {}, ids));
  assert.deepEqual(deleted, ['first', 'second'].map(id => base + '/api/projects/' + id));
  request.delete = async () => ({ ok: () => true, json: () => ({ deletedCount: 0 }) });
  await assert.rejects(deleteProjects(request, base, {}, ids));
});

test('project ordering checks both fixtures, single hit and the entire empty result', () => {
  const pair = ['Z-run', 'A-run'];
  checkRows(['old', 'Z-run', 'A-run'], pair, pair);
  checkRows(['A-run', 'old', 'Z-run'], pair, pair.toReversed());
  for (const rows of [[], ['Z-run'], pair.toReversed(), [...pair, 'Z-run']]) {
    assert.throws(() => checkRows(rows, pair, pair));
  }
  checkRows(['Z-run'], pair, ['Z-run']);
  checkRows([], pair, []);
  assert.throws(() => checkRows(['old', 'Z-run'], pair, ['Z-run']));
  assert.throws(() => checkRows(['old'], pair, []));
});

let browser;
test.after(async () => (await browser)?.close());
async function localPage(t, html) {
  browser ??= loadPlaywright().chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH,
  });
  const page = await (await browser).newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(3000);
  await page.route('**/*', route => route.fulfill({ contentType: 'text/html; charset=utf-8', body: html }));
  await page.goto(base + '/c/new');
  return page;
}

test('cleanup shares refreshed browser auth even if only one create succeeded', async t => {
  const page = await localPage(t, '<main></main>');
  const calls = [];
  const request = { delete: async (url, { headers }) => {
    calls.push([url, headers.authorization]);
    return { ok: () => true, json: () => ({ deletedCount: 1 }) };
  } };
  const ids = new Set();
  const cleanup = prepareCleanupWith(page, base, 'initial', ids, deleteProjects);
  await page.route('**/api/auth/refresh', route => route.fulfill({ json: { token: 'current' } }));
  await page.evaluate(() => fetch('/api/auth/refresh', { method: 'POST' }).then(r => r.json()));
  t.mock.method(page.request, 'delete', request.delete);
  const report = await runChecks({ projects() { ids.add('one'); throw Error('second failed'); } },
    () => {}, cleanup);
  assert.equal(report.exitCode, 1);
  assert.equal(report.cleanup, 'PASS');
  assert.deepEqual(calls, [[base + '/api/projects/one', 'Bearer current']]);
});

test('two round trips show the active directory and reject a wrong school URL', async t => {
  const page = await localPage(t, `
    <button data-testid="nav-files" onclick="rail.innerHTML=files.innerHTML">我的文件</button>
    <button data-testid="nav-school" onclick="rail.innerHTML=school.innerHTML">学校材料</button>
    <div id="rail"></div>
    <template id="files"><div data-testid="sidebar-files-directory"><div data-testid="my-files-tree">
      <button data-testid="my-files-root">我的文件</button></div></div></template>
    <template id="school"><div data-testid="sidebar-school-directory"><div data-testid="school-files-directory">
      <p>还没有有权的部门</p></div></div></template>`);
  const states = [];
  await directories(page, base, async () => states.push(await page.locator('#rail').innerText()));
  assert.deepEqual(states, ['我的文件', '还没有有权的部门', '我的文件', '还没有有权的部门']);
  await page.getByTestId('nav-school').evaluate(el =>
    el.addEventListener('click', () => history.pushState({}, '', '/search')));
  await assert.rejects(directories(page, base, () => {}));
});

test('department words pass as shipped and fail when any panel or filter word goes back to 场', async t => {
  const panel = words => `
    <button data-testid="nav-files" onclick="rail.innerHTML='<div data-testid=my-files-tree>我的文件</div>'">我的文件</button>
    <button data-testid="nav-school" onclick="show()">学校材料</button>
    <div id="rail"></div><button data-testid="composer-materials-toggle" onclick="bar.hidden=!bar.hidden">材料</button><p id="bar" hidden></p>
    <div role="dialog" aria-label="按列筛选" id="pop" hidden></div>
    <script>
      const w = ${JSON.stringify(words)};
      bar.textContent = w.bar;
      async function openField(button, id) {
        const { items } = await (await fetch('/api/pico/v1/edu/materials?field_id=' + id)).json();
        button.insertAdjacentHTML('afterend', items.length
          ? w.listed + '<ul>' + items.map(i => '<li>' + i.title + '</li>').join('') + '</ul>' : '<p>' + w.empty + '</p>');
      }
      addEventListener('keydown', () => { pop.hidden = true; });
      async function show() {
        const { fields } = await (await fetch('/api/pico/v1/edu/fields')).json();
        const set = list => [...new Set(list)].map(v => '<label><input type="checkbox">' + v + '</label>').join('');
        pop.innerHTML = '<legend>归属</legend>' + set(fields.map(f => f.followed ? w.followed : w.mine)) +
          '<legend>' + w.type + '</legend>' + set(fields.map(f => w[f.type]));
        rail.innerHTML = '<div data-testid="sidebar-school-directory"><div data-testid="school-files-directory">' +
          '<input placeholder="' + w.search + '"><button onclick="pop.hidden=false;document.querySelector(\\'#pop input\\').focus()">筛选</button>' +
          (fields.map(f => '<section><button data-testid="school-dir-folder-toggle-' + f.id +
            '" onclick="openField(this,' + "'" + f.id + "'" + ')">▸' + f.name + '</button></section>').join('') || '<p>' + w.none + '</p>') + '</div></div>';
      }
    </script>`;
  const words = {
    search: '筛部门或文档…', none: '还没有有权的部门', mine: '我的部门', followed: '关注的部门', type: '部门类型',
    semi_permanent: '长期部门', personal: '我的资料', temporary: '临时小组',
    empty: '这里没有文档', listed: '', bar: '默认可搜负责的部门 · 未勾选不读正文',
  };
  const run = async changed => {
    const page = await localPage(t, panel({ ...words, ...changed }));
    page.setDefaultTimeout(800);
    await page.route('**/api/pico/v1/edu/fields', route => route.fulfill({
      json: { fields: [{ id: 'x', name: '运动场', type: 'semi_permanent' }] },
    }));
    return departmentWords(page, base, {}, () => {});
  };
  await run({});
  for (const changed of [
    { search: '筛场或文档…' }, { none: '还没有有权的场' }, { mine: '我的场' }, { followed: '关注的场' },
    { type: '场类型' }, { semi_permanent: '长期场' }, { temporary: '临时场' },
    { empty: '这场没有文档' }, { listed: '本场文档' }, { bar: '默认可搜负责的场 · 未勾选不读正文' },
  ]) await assert.rejects(run(changed), undefined, JSON.stringify(changed));
});

async function emptyPage(t, extra = '') {
  const page = await localPage(t, `<button data-testid="new-chat-button">新会话</button>
    <div data-testid="sidebar-task-history">
    <button aria-expanded="false" onclick="toggle(this,create)">项目夹</button>
    ${extra}
    <button aria-label="新建项目"></button>
    <button hidden id="create" onclick="dialog.showModal()">新建项目</button>
    <button aria-expanded="true" onclick="toggle(this,list)">未分组</button>
    <div id="list" style="height:100px" class="ReactVirtualized__List"></div></div>
    <dialog id="dialog"><label>项目名称<input></label></dialog>
    <script>
      function toggle(button, body) { body.hidden = !body.hidden; button.ariaExpanded = String(!body.hidden); }
      if (sessionStorage.test) {
        fetch('/api/projects?sortBy=lastConversationAt&sortDirection=desc&limit=25');
        fetch('/api/convos?projectId=unassigned');
        const rail = document.querySelector('[data-testid="sidebar-task-history"]');
        const post = () => fetch('${sync}', { method: 'POST' });
        addEventListener('focus', post);
        addEventListener('popstate', () => {
          if (location.pathname !== '/c/new') {
            rail.remove();
            document.body.insertAdjacentHTML('beforeend', '<h1>已离开</h1>');
          } else {
            document.body.append(rail);
            post();
          }
        });
      }
    </script>`);
  await prepareSidebar(page, base);
  await page.evaluate(() => sessionStorage.test = 'run');
  return page;
}

test('both empty endpoints must be exercised, CTA opens and both sections toggle', async t => {
  const page = await emptyPage(t);
  const checks = emptyAndUnmountChecks(page, base);
  await checks.doubleEmpty();
  assert.equal(await page.getByRole('dialog').isVisible(), false);
  await checks.unmount();
});

test('an unexpected search box fails doubleEmpty alone when the unassigned cache is fresh', async t => {
  const page = await emptyPage(t, '<input aria-label="搜索项目">');
  const report = await runSidebarChecks(emptyAndUnmountChecks(page, base),
    () => page.screenshot(), () => {}, []);
  assert.equal(report.checks[0].error, 'assertion');
  assert.deepEqual(report.checks.map(row => [row.name, row.status]), [
    ['doubleEmpty', 'FAIL'], ['unmount', 'PASS'],
  ]);
  assert.equal(report.exitCode, 1);
});

const pair = ['Z-run', 'A-run'];
const sync = '/api/pico/task-conversations/sync';

test('default sync interception survives navigation and reload', async t => {
  const page = await localPage(t, '<main></main>');
  let writes = 0;
  await page.route(base + sync, route => {
    writes++;
    return route.fulfill({ json: { created: 1 } });
  });
  await prepareSidebar(page, base);
  await page.goto(base + '/c/new');
  const post = () => page.evaluate(url => fetch(url, { method: 'POST' }).then(r => r.json()), sync);
  assert.deepEqual(await post(), { created: 0 });
  await page.reload();
  assert.deepEqual(await post(), { created: 0 });
  assert.equal(writes, 0);
});

test('creation waits for the loaded sidebar and records a matching 201 after a 401', async t => {
  const page = await localPage(t, `<div data-testid="sidebar-task-history">
    <button aria-expanded="true" id="folders">项目夹</button>
    <button aria-label="新建项目" onclick="dialog.showModal()"></button>
    <div id="rows"></div></div>
    <dialog id="dialog"><label>项目名称<input></label><button id="submit">创建项目</button></dialog>
    <script>
      submit.onclick = async () => {
        const name = document.querySelector('input').value;
        const create = () => fetch('/api/projects', {
          method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({name}),
        });
        let r = await create();
        if (r.status === 401) r = await create();
        const p = await r.json();
        dialog.close();
        rows.innerHTML += '<button>' + p.name + '</button>';
        history.pushState({}, '', '/projects/' + p._id);
      };
    </script>`);
  const order = [];
  await page.route(base + '/api/projects', route => {
    const { name } = route.request().postDataJSON();
    order.push(name);
    return order.filter(x => x === name).length === 1
      ? route.fulfill({ status: 401, json: {} })
      : route.fulfill({ status: 201, json: { name, _id: 'id-' + name } });
  });
  const ids = new Set();
  await assert.rejects(createProjects(page, base, ids, pair), { name: 'TimeoutError' });
  assert.equal(await page.getByRole('dialog').isVisible(), false);
  assert.deepEqual(order, []);
  await page.evaluate(() => document.querySelector('#folders').ariaExpanded = 'false');
  await createProjects(page, base, ids, pair);
  assert.deepEqual(order, pair.flatMap(x => [x, x]));
  assert.deepEqual([...ids], pair.map(name => 'id-' + name));
});

test('console errors belong to the failing action including its capture', async () => {
  const errors = [];
  const report = await runSidebarChecks({
    projectControls() {},
    directories() { errors.push('console'); },
    syncFailure() {},
    unmount() {},
  }, name => { if (name === 'unmount.png') errors.push('pageerror'); }, () => {}, errors);
  assert.deepEqual(report.checks.map(row => row.status), ['PASS', 'FAIL', 'PASS', 'FAIL']);
  assert.deepEqual(report.checks[1].errors, ['console']);
  assert.deepEqual(report.checks[3].errors, ['pageerror']);
  assert.equal(report.exitCode, 1);
});

for (const extra of ['none', 'other console', 'rejection', 'prevented rejection', 'late error',
  'cleared', 'disabled', 'refetch']) {
  test('focus 500 and delayed response after unmount, ' + extra, async t => {
    const page = await localPage(t, `<main><div data-testid="sidebar-task-history">
      <button>项目夹</button><button>未分组</button>
      <div class="ReactVirtualized__List" style="height:100px"></div>
      <ul>${pair.map(name => '<li><button aria-expanded="false" aria-label="' + name +
        '" onclick="this.ariaExpanded=String(this.ariaExpanded!==&quot;true&quot;)">' +
        name + '</button></li>').join('')}</ul></div></main>
      <script>
        const main = document.querySelector('main');
        const initial = main.innerHTML;
        const post = () => fetch('${sync}', {method:'POST'});
        addEventListener('focus', async () => {
          const r = await post();
          const result = await r.json();
          if (!r.ok) {
            console.error('Pico task conversation sync failed', new Error(result.message));
            if (window.extra === 'other console') console.error('another error');
            if (window.extra === 'prevented rejection') {
              addEventListener('unhandledrejection', event => event.preventDefault());
            }
            if (window.extra.includes('rejection')) Promise.reject(Error('rejected'));
            if (window.extra === 'cleared') document.querySelector('ul').remove();
            if (window.extra === 'disabled') document.querySelector('li button').disabled = true;
          } else {
            window.finished = document.querySelector('[data-testid=sidebar-task-history]') === null;
            if (window.extra === 'late error') console.error('late error');
          }
        });
        addEventListener('popstate', () => {
          if (location.pathname !== '/c/new') {
            main.innerHTML = '<h1>已离开</h1>';
            return;
          }
          main.innerHTML = initial;
          if (window.extra === 'refetch') fetch('/api/convos?projectId=unassigned');
          post();
        });
      </script>`);
    await page.evaluate(value => window.extra = value, extra);
    const errors = [];
    page.on('console', msg => { if (msg.type() === 'error') errors.push('console'); });
    page.on('pageerror', () => errors.push('pageerror'));
    await prepareSidebar(page, base);
    const report = await runSidebarChecks({
      failure: () => syncFailure(page, base, errors, pair),
      unmount: () => unmount(page, base, performance.now()),
    }, () => page.screenshot(), () => {}, errors);
    assert.equal(await page.evaluate(() => window.finished), true);
    assert.equal(report.exitCode, extra === 'none' ? 0 : 1);
    const failed = report.checks.filter(row => row.status === 'FAIL').map(row => row.name);
    const late = extra === 'late error' || extra === 'refetch';
    assert.deepEqual(failed, extra === 'none' ? [] : [late ? 'unmount' : 'failure']);
  });
}

test('a project menu also has aria-expanded but does not count as a filter hit', async t => {
  const page = await localPage(t, `<ul><li><div>
    <button aria-expanded="false" aria-label="项目名"><span>项目名</span></button>
    <div><button aria-expanded="false" aria-haspopup="menu" aria-label="更多选项"></button></div>
  </div></li></ul>`);
  assert.deepEqual(await projectRows(page).allInnerTexts(), ['项目名']);
});
