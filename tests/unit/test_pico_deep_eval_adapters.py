"""#1646: offline adapters, actual CLI/_invoke and deployment dependency resolution."""
import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest
from pico_deep_eval_edu import DRILL_SCHOOL_ID
from pico_deep_eval_edu_live import _command, _events, _invoke

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/pico_deep_eval_adapters.py'
EVENT = {'id': 'event-a', 'kind': 'llm', 'points': '0.123',
         'tokens_unknown': False, 'estimated': False}


@pytest.fixture
def adapter():
    return importlib.import_module('pico_deep_eval_adapters')


@pytest.fixture
def cli_env(tmp_path):
    """Fake external transports only; run the actual adapter/coordinator processes."""
    docker = tmp_path / 'docker'
    docker.write_text(f'''#!{sys.executable}
import json, os, sys
if sys.argv[1] == 'exec':
    request = json.load(sys.stdin)
    if request['action'] == 'usage_events': result = {{'events': [{EVENT!r}]}}
    elif request['action'] == 'close_sandbox': result = {{s: {{'absent': True}} for s in request['session_ids']}}
    else: result = {{'workspace_key': 'school/member/conv', 'workspace': {{'idle': True}}}}
    print(json.dumps(result))
elif sys.argv[1] == 'ps': print('')
else: raise RuntimeError('unexpected docker call')
''')
    docker.chmod(0o755)
    (tmp_path / 'psycopg.py').write_text('''
class Connection:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, sql, params):
        assert "kind='debit'" in sql and "billed_to='member'" in sql
        assert 'school_id=%s' in sql and 'pico_event_id=ANY(%s)' in sql
        assert params[1] == ['event-a']
        return self
    def fetchall(self): return [('event-a', '0.123')]
def connect(dsn, **kw):
    assert dsn == 'synthetic-dsn'
    assert 'default_transaction_read_only=on' in kw['options']
    return Connection()
''')
    return {**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ['PATH'],
            'PYTHONPATH': str(tmp_path), 'PICO_DEEP_EVAL_API_CONTAINER': 'synthetic-api',
            'PICO_DEEP_EVAL_EDU_DSN': 'synthetic-dsn'}


def invoke_cli(mode, payload, env):
    return subprocess.run([sys.executable, str(SCRIPT), mode], input=payload,
                          capture_output=True, text=True, env=env, timeout=10, check=False)


@pytest.mark.parametrize('action,fields,expected', [
    ('usage_events', {'run_id': 'run-a'}, {'events': [EVENT]}),
    ('residuals', {'conversation_id': 'conv', 'run_id': 'run-a'},
     {'residual_containers_after_stop': 0, 'residual_locks_after_stop': 0,
      'workspace_idle': True}),
    ('lifecycle_state', {'conversation_id': 'conv'},
     {'containers': {}, 'workspace': {'idle': True}}),
    ('close_sandbox', {'conversation_id': 'conv', 'session_ids': ['session-a']},
     {'session-a': {'absent': True}}),
])
def test_probe_actual_invoke(cli_env, action, fields, expected):
    def run(args, **kw): return subprocess.run(args, env=cli_env, check=False, **{k: v for k, v in kw.items() if k != "check"})
    body = _invoke(_command(f'{sys.executable} {SCRIPT} probe'),
                   {'action': action, **fields}, run)
    assert body == expected
    if action == 'usage_events': assert _events(body) == [EVENT]


def test_ledger_actual_invoke(cli_env):
    body = _invoke([sys.executable, str(SCRIPT), 'ledger'],
                   {'school_id': DRILL_SCHOOL_ID, 'run_id': 'run-a',
                    'pico_event_ids': ['event-a']},
                   lambda args, **kw: subprocess.run(args, env=cli_env, check=False, **{k: v for k, v in kw.items() if k != "check"}))
    assert body == {'rows': [{'pico_event_id': 'event-a', 'points': '0.123'}]}


@pytest.mark.parametrize('mode,payload,reason', [
    ('probe', '{', 'JSON'), ('probe', '[]', 'object'),
    ('probe', '{}', 'action'), ('probe', '{"action":"unknown"}', 'action'),
    ('probe', '{"action":"usage_events"}', 'run_id'),
    ('probe', '{"action":"residuals","conversation_id":"conv"}', 'run_id'),
    ('probe', '{"action":"lifecycle_state"}', 'conversation_id'),
    ('probe', '{"action":"close_sandbox","session_ids":[]}', 'conversation_id'),
    ('probe', '{"action":"close_sandbox","conversation_id":"conv"}', 'session_ids'),
    ('ledger', '{"run_id":"run-a","pico_event_ids":[]}', 'school_id'),
    ('ledger', '{"school_id":"other","run_id":"run-a","pico_event_ids":[]}', 'school'),
    ('ledger', json.dumps({'school_id': DRILL_SCHOOL_ID, 'pico_event_ids': []}), 'run_id'),
    ('ledger', json.dumps({'school_id': DRILL_SCHOOL_ID, 'run_id': 'run-a'}), 'pico_event_ids'),
    ('ledger', json.dumps({'school_id': DRILL_SCHOOL_ID, 'run_id': 'run-a',
                          'pico_event_ids': ['other-run-event']}), 'run'),
])
def test_cli_rejects(cli_env, mode, payload, reason):
    result = invoke_cli(mode, payload, cli_env)
    assert result.returncode != 0
    assert result.stderr.startswith('adapter ')
    assert reason.lower() in result.stderr.lower()
    assert result.stdout == ''


def test_transport_failures_are_errors(adapter, monkeypatch):
    def timeout(*args, **kw): raise subprocess.TimeoutExpired('synthetic', 25)
    monkeypatch.setenv('PICO_DEEP_EVAL_API_CONTAINER', 'synthetic-api')
    monkeypatch.setattr(adapter.subprocess, 'run', timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        adapter.probe({'action': 'usage_events', 'run_id': 'run-a'})


@pytest.fixture
async def pico_db(tmp_path, monkeypatch):
    from app import db
    from app.db import Base, EventRow, RunRow, TaskRow, UsageEventRow
    from app.settings import get_settings
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    monkeypatch.setattr(db, '_engine', None)
    monkeypatch.setattr(db, '_Session', None)
    path = tmp_path / 'pico.sqlite'
    engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
    async with engine.begin() as conn: await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine)() as session:
        for suffix, school, member in [('a', DRILL_SCHOOL_ID, 'member-a'),
                                      ('b', DRILL_SCHOOL_ID, 'member-b'),
                                      ('empty', DRILL_SCHOOL_ID, 'member-a'),
                                      ('other', 'other-school', 'member-other')]:
            session.add(TaskRow(id=f'task-{suffix}', school_id=school,
                                membership_id=member, conversation_id=f'conv-{suffix}'))
            await session.flush()
            session.add(RunRow(id=f'run-{suffix}', task_id=f'task-{suffix}', status='succeeded'))
            await session.flush()
            session.add(EventRow(run_id=f'run-{suffix}', seq=1, type='sandbox.session',
                                 payload_json=json.dumps({'session_id': f'session-{suffix}'})))
            if suffix == 'a':
                session.add(EventRow(run_id='run-a', seq=2, type='sandbox.session',
                                     payload_json='{"session_id":"session-a2"}'))
            for i in range(205 if suffix == 'a' else 0 if suffix == 'empty' else 1):
                session.add(UsageEventRow(id=f'event-{suffix}-{i}', school_id=school,
                    membership_id=member, run_id=f'run-{suffix}', kind='search',
                    idempotency_key=f'event-{suffix}-{i}',
                    tokens_unknown=1, estimated=0, extra_json='{"calls":1}'))
        await session.commit()
    await engine.dispose()
    monkeypatch.setenv('PICO_DATABASE_URL', f'sqlite+aiosqlite:///{path}')
    get_settings.cache_clear()
    yield path
    get_settings.cache_clear()


async def test_usage_reuses_all_raw_rows_and_tenant_source(adapter, pico_db):
    from app.db import UsageEventRow
    from app.usage_ledger import usage_event_dict
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    result = await adapter.pico_data({'action': 'usage_events', 'run_id': 'run-a'}, DRILL_SCHOOL_ID)
    assert len(result['events']) == 205  # No teacher-list 200-row truncation.
    assert {e['id'] for e in result['events']} == {f'event-a-{i}' for i in range(205)}
    engine = create_async_engine(f'sqlite+aiosqlite:///{pico_db}')
    async with async_sessionmaker(engine)() as session:
        expected = usage_event_dict(await session.get(UsageEventRow, 'event-a-0'))
    await engine.dispose()
    assert next(e for e in result['events'] if e['id'] == expected['id']) == {
        k: expected[k] for k in EVENT}
    for rid in ['run-other', 'missing']:
        with pytest.raises(ValueError):
            await adapter.pico_data({'action': 'usage_events', 'run_id': rid}, DRILL_SCHOOL_ID)
    assert await adapter.pico_data({'action': 'usage_events', 'run_id': 'run-empty'}, DRILL_SCHOOL_ID) == {'events': []}
    assert (await adapter.pico_data({'action': 'usage_events', 'run_id': 'run-b'},
                                   DRILL_SCHOOL_ID))['events'][0]['id'] == 'event-b-0'


async def test_workspace_probe_and_residual_counts(adapter, pico_db, monkeypatch):
    from pico_orchestrator.true_pi import runner
    monkeypatch.setattr(runner, 'runner_url', lambda: 'https://runner.example')
    monkeypatch.setattr(runner, 'runner_token', lambda: 'synthetic-token')
    original = httpx.AsyncClient
    busy = [False]
    def respond(request):
        assert request.url.params['idle_only'] == 'true'
        assert request.headers['x-pico-runner-token'] == 'synthetic-token'
        return httpx.Response(409, json={'ok': False, 'code': 'runner.workspace_busy'}) if busy[0] else httpx.Response(200, json={'files': [], 'truncated': False})
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    for value in [False, True]:
        busy[0] = value
        state = await adapter.pico_data({'action': 'lifecycle_state',
                                         'conversation_id': 'conv-a'}, DRILL_SCHOOL_ID)
        assert state['workspace']['idle'] is not value
        monkeypatch.setattr(adapter, 'read_pico', lambda p, state=state: state)
        monkeypatch.setattr(adapter, 'container_runs', lambda key: {'box-a': 'run-a'})
        assert adapter.probe({'action': 'residuals', 'conversation_id': 'conv-a',
                              'run_id': 'run-a'}) == {
            'residual_containers_after_stop': 1, 'residual_locks_after_stop': int(value),
            'workspace_idle': not value}


async def test_close_checks_conversation_and_authenticated_destroy(adapter, pico_db, monkeypatch):
    from pico_orchestrator import sandbox_sidecar
    from pico_orchestrator.gateway import ToolError
    calls = []
    absent, foreign, still_present = set(), set(), [False]
    destroyed = []
    async def sidecar(method, path, *, params):
        sid = path.split('/')[4]
        assert params == {'school_id': DRILL_SCHOOL_ID, 'membership_id': 'member-a'}
        calls.append((method, sid))
        if sid in foreign: raise ToolError('sandbox.forbidden', 'wrong owner')
        if sid in absent: raise ToolError('sandbox.session_not_found', 'absent')
        if method == 'POST' and not still_present[0]:
            absent.add(sid); destroyed.append(sid)
        return {'session_id': sid}
    monkeypatch.setattr(sandbox_sidecar, 'sidecar_json', sidecar)
    def request(sids, conv='conv-a'):
        return {'action': 'close_sandbox', 'conversation_id': conv, 'session_ids': sids}
    for req in [request(['session-other']), request(['session-a'], 'conv-other'),
                request(['session-b']), request(['session-a'], 'missing'),
                request(['session-a', 'session-b'])]:
        with pytest.raises(ValueError): await adapter.pico_data(req, DRILL_SCHOOL_ID)
    assert calls == []
    foreign.add('session-a')
    with pytest.raises(ToolError): await adapter.pico_data(request(['session-a']), DRILL_SCHOOL_ID)
    assert calls == [('POST', 'session-a')]
    assert destroyed == []  # The destroy endpoint checks school/member before mutation.
    foreign.clear(); calls.clear()
    assert await adapter.pico_data(request(['session-a']), DRILL_SCHOOL_ID) == {
        'session-a': {'absent': True}}
    assert calls == [('POST', 'session-a'), ('GET', 'session-a')]
    calls.clear()
    assert await adapter.pico_data(request(['session-a']), DRILL_SCHOOL_ID) == {
        'session-a': {'absent': True}}
    assert calls == [('POST', 'session-a'), ('GET', 'session-a')]
    absent.clear(); still_present[0] = True
    with pytest.raises(RuntimeError): await adapter.pico_data(request(['session-a']), DRILL_SCHOOL_ID)


def test_container_mount_probe(adapter, monkeypatch):
    responses = ['box-a\nbox-b\n', json.dumps([
        {'Id': 'box-a', 'Config': {'Labels': {'pico.ws.run': 'run-a'}},
         'Mounts': [{'Destination': '/workspace', 'Source': '/root/school/member/conv'}]}]), json.dumps([
        {'Id': 'box-b', 'Config': {'Labels': {'pico.ws.run': 'run-b'}},
         'Mounts': [{'Destination': '/workspace', 'Source': '/root/other/member/conv'}]},
    ])]
    calls = []
    def run(args, **kw):
        calls.append(args)
        return NS(returncode=0, stdout=responses.pop(0), stderr='')
    monkeypatch.setattr(adapter.subprocess, 'run', run)
    assert adapter.container_runs('school/member/conv') == {'box-a': 'run-a'}
    assert 'label=pico.ws=1' in calls[0]


@pytest.mark.parametrize('location', ['root', 'global', 'missing', 'broken'])
def test_sse_resolution_without_librechat(tmp_path, location):
    for name in ['pico_deep_eval_browser.mjs', 'pico_deep_eval_browser_lib.mjs',
                 'night-sandbox/lib.mjs']:
        target = tmp_path / 'scripts' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / 'scripts' / name, target)
    if location != 'missing':
        package = tmp_path / ('.npm-global/lib/node_modules/sse.js' if location == 'global' else 'node_modules/sse.js')
        package.mkdir(parents=True)
        (package / 'package.json').write_text('{"type":"module","main":"index.js"}')
        (package / 'index.js').write_text("throw new Error('package broken')" if location == 'broken' else 'export class SSE {}')
    result = subprocess.run(['node', '--input-type=module', '-e',
        f"await import({json.dumps((tmp_path / 'scripts/pico_deep_eval_browser.mjs').as_uri())})"],
        env={**os.environ, 'HOME': str(tmp_path), 'NODE_PATH': ''},
        capture_output=True, text=True, timeout=10, check=False)
    if location in {'root', 'global'}:
        assert result.returncode == 0, result.stderr
    elif location == 'broken':
        assert result.returncode != 0
        assert 'package broken' in result.stderr
        assert 'sse.js not found' not in result.stderr
    else:
        assert result.returncode != 0
        assert 'sse.js not found' in result.stderr
        assert 'npm install' in result.stderr


async def test_finished_run_is_read_fresh_and_unknown_stays_unknown(adapter, pico_db):
    from app.db import UsageEventRow
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    request = {'action': 'usage_events', 'run_id': 'run-empty'}
    assert await adapter.pico_data(request, DRILL_SCHOOL_ID) == {'events': []}
    engine = create_async_engine(f'sqlite+aiosqlite:///{pico_db}')
    async with AsyncSession(engine) as session:
        session.add(UsageEventRow(id='late', idempotency_key='late', school_id=DRILL_SCHOOL_ID,
            membership_id='member-a', run_id='run-empty', kind='llm', tokens_unknown=1,
            estimated=1))
        await session.commit()
    await engine.dispose()
    assert await adapter.pico_data(request, DRILL_SCHOOL_ID) == {'events': [
        {'id': 'late', 'kind': 'llm', 'points': None, 'tokens_unknown': True, 'estimated': True}]}


async def test_cli_executes_real_api_read_code_against_synthetic_db(pico_db, cli_env, tmp_path):
    docker = tmp_path / 'docker'
    docker.write_text(f'''#!{sys.executable}
import sys
assert sys.argv[1:3] == ['exec', '-i']
exec(compile(sys.argv[-1], '<adapter-source>', 'exec'))
''')
    docker.chmod(0o755)
    result = invoke_cli('probe', json.dumps({'action': 'usage_events', 'run_id': 'run-a'}), cli_env)
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)['events']) == 205
    result = invoke_cli('probe', json.dumps({'action': 'usage_events', 'run_id': 'run-other'}), cli_env)
    assert result.returncode != 0
    assert 'drill school' in result.stderr


def test_main_reports_timeout_and_bad_source_json(adapter, monkeypatch, capsys):
    import io
    monkeypatch.setattr(sys, 'argv', ['adapter', 'probe'])
    for exception in [TimeoutError('deadline'), json.JSONDecodeError('bad JSON', '', 0)]:
        monkeypatch.setattr(sys, 'stdin', io.StringIO('{"action":"usage_events","run_id":"run"}'))
        def fail(request, exception=exception): raise exception
        monkeypatch.setattr(adapter, 'probe', fail)
        assert adapter.main() == 1
        captured = capsys.readouterr()
        assert captured.out == ''
        assert type(exception).__name__ in captured.err


def test_ledger_keeps_raw_duplicate_null_empty_rows(adapter, monkeypatch):
    calls = []
    rows = [('event-a', '0.123000000000000001'), ('event-a', None)]
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def execute(self, sql, params):
            calls.append((sql, params))
            return self
        def fetchall(self): return rows
    def connect(dsn, **kw):
        assert kw['options'] == '-c default_transaction_read_only=on -c statement_timeout=5000'
        return Connection()
    monkeypatch.setitem(sys.modules, 'psycopg', NS(connect=connect))
    monkeypatch.setenv('PICO_DEEP_EVAL_EDU_DSN', 'synthetic-dsn')
    monkeypatch.setattr(adapter, 'probe', lambda r: {'events': [EVENT]})
    request = {'school_id': DRILL_SCHOOL_ID, 'run_id': 'run-a', 'pico_event_ids': ['event-a']}
    assert adapter.ledger(request) == {'rows': [
        {'pico_event_id': 'event-a', 'points': '0.123000000000000001'},
        {'pico_event_id': 'event-a', 'points': None}]}
    assert calls[0][1] == (DRILL_SCHOOL_ID, ['event-a'])
    assert "kind='debit'" in calls[0][0] and "billed_to='member'" in calls[0][0]
    rows.clear()
    assert adapter.ledger(request) == {'rows': []}
    with pytest.raises(ValueError): adapter.ledger({**request, 'pico_event_ids': ['foreign']})
    assert len(calls) == 2  # Foreign event is refused before the PG query.


async def test_missing_database_is_not_created(adapter, monkeypatch, tmp_path):
    from app.settings import get_settings
    from sqlalchemy.exc import OperationalError
    path = tmp_path / 'missing.sqlite'
    monkeypatch.setenv('PICO_DATABASE_URL', f'sqlite+aiosqlite:///{path}')
    get_settings.cache_clear()
    try:
        with pytest.raises(OperationalError):
            await adapter.pico_data({'action': 'usage_events', 'run_id': 'run'}, DRILL_SCHOOL_ID)
        assert not path.exists()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize('field', list(EVENT))
def test_missing_raw_event_fields_fail(adapter, monkeypatch, field):
    # The actual source projects each required column; coordinator validation remains shared.
    bad = {k: v for k, v in EVENT.items() if k != field}
    if field == 'kind': bad['kind'] = ''  # Coordinator permits missing kind for old llm rows.
    monkeypatch.setattr(adapter, 'read_pico', lambda request: {'events': [bad]})
    with pytest.raises(ValueError):
        adapter.probe({'action': 'usage_events', 'run_id': 'run'})


@pytest.mark.parametrize('state', ['gone', 'present', 'recheck_timeout'])
def test_review_container_removal_is_rechecked(adapter, monkeypatch, state):
    calls = []
    own = {'Id': 'box-own', 'Config': {'Labels': {'pico.ws.run': 'run-a'}},
           'Mounts': [{'Destination': '/workspace', 'Source': '/ws/school/member/conv'}]}
    def run(args, **kw):
        calls.append(args)
        if args[1] == 'inspect':
            if 'box-other' in args:
                return NS(returncode=1, stdout='', stderr='container disappeared or inspect failed')
            return NS(returncode=0, stdout=json.dumps([own]), stderr='')
        if 'id=box-other' in args:
            if state == 'recheck_timeout': raise subprocess.TimeoutExpired(args, 25)
            return NS(returncode=0, stdout='' if state == 'gone' else 'box-other', stderr='')
        assert args == ['docker', 'ps', '-aq', '--filter', 'label=pico.ws=1']
        return NS(returncode=0, stdout='box-own\nbox-other\n', stderr='')
    monkeypatch.setattr(adapter.subprocess, 'run', run)
    if state == 'gone':
        assert adapter.container_runs('school/member/conv') == {'box-own': 'run-a'}
    else:
        with pytest.raises(subprocess.TimeoutExpired if state == 'recheck_timeout' else RuntimeError):
            adapter.container_runs('school/member/conv')
    assert ['docker', 'ps', '-aq', '--filter', 'id=box-other'] in calls
    assert all(len(args) == 3 for args in calls if args[1] == 'inspect')


@pytest.mark.parametrize('state', ['expired', 'already_absent', 'other_school', 'other_member'])
async def test_review_close_without_screenshot_get(adapter, pico_db, monkeypatch, state):
    import time

    from pico_orchestrator.gateway import ToolError
    from sandbox_worker import runtime as module

    runtime, closed, synced = module.SandboxRuntime(), [], []
    async def close(): closed.append('session-a')
    async def save_login(*args, **kw): return None
    async def sync(session):
        synced.append(session.session_id)
        if closed: raise RuntimeError('screenshot of closed page after TTL purge')
    monkeypatch.setattr(runtime, '_save_login', save_login)
    monkeypatch.setattr(runtime, '_sync', sync)
    window = module.SandboxWindow('window-a', 'browser', NS(close=close))
    session = module.SandboxSession(
        session_id='session-a', school_id=DRILL_SCHOOL_ID, membership_id='member-a',
        run_id='run-a', workspace_id='workspace-a', url='', title='', h1='',
        screenshot_png=b'', created_at=time.time() - module.SESSION_TTL_S - 1,
        windows=[window])
    if state == 'other_school': session.school_id = 'other-school'
    if state == 'other_member': session.membership_id = 'member-b'
    if state != 'already_absent': runtime._sessions['session-a'] = session
    monkeypatch.setattr(module, 'RUNTIME', runtime)
    monkeypatch.setenv('PICO_SANDBOX_URL', 'embedded')
    request = {'action': 'close_sandbox', 'conversation_id': 'conv-a', 'session_ids': ['session-a']}
    if state in {'other_school', 'other_member'}:
        with pytest.raises(ToolError) as error:
            await adapter.pico_data(request, DRILL_SCHOOL_ID)
        assert error.value.code == 'sandbox.forbidden'
        assert runtime._sessions['session-a'] is session
        assert closed == []
    else:
        assert await adapter.pico_data(request, DRILL_SCHOOL_ID) == {'session-a': {'absent': True}}
        assert runtime._sessions == {}
        assert closed == (['session-a'] if state == 'expired' else [])
    assert synced == []


@pytest.fixture
async def failed_tool_probe(pico_db):
    from app.db import RunRow, UsageEventRow
    from app.usage_ledger import export_usage_events
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    engine = create_async_engine(f'sqlite+aiosqlite:///{pico_db}')
    async with AsyncSession(engine) as session:
        run = await session.get(RunRow, 'run-empty')
        run.status = 'failed'
        for kind, model in [('search', 'web_search'), ('image', 'gemini-3-pro-image')]:
            session.add(UsageEventRow(id=kind, kind=kind, model=model, idempotency_key=kind,
                school_id=DRILL_SCHOOL_ID, membership_id='member-a', run_id=run.id,
                tokens_unknown=1, extra_json='{"ok":true}'))
        await session.commit()
        exported = (await export_usage_events(session, limit=1000))['events']
    await engine.dispose()
    probe = await importlib.import_module('pico_deep_eval_adapters').pico_data(
        {'action': 'usage_events', 'run_id': 'run-empty'}, DRILL_SCHOOL_ID)
    return probe['events'], [e for e in exported if e['run_id'] == 'run-empty']


def test_failed_tool_probe_matches_export(failed_tool_probe):
    events, exported = failed_tool_probe
    assert {e['id']: e['points'] for e in exported} == {'search': '0.000', 'image': '0.000'}
    assert {e['id']: e for e in events} == {
        e['id']: {key: e[key] for key in EVENT} for e in exported
    }


async def test_isolated_debits_page_all_released_events_and_read_without_reposting(
        adapter, pico_db):
    from app.db import TaskRow, UsageEventRow
    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    engine = create_async_engine(f'sqlite+aiosqlite:///{pico_db}')
    async with AsyncSession(engine) as session:
        await session.execute(update(TaskRow).where(TaskRow.school_id == DRILL_SCHOOL_ID)
                              .values(school_id='deep-eval'))
        await session.execute(update(UsageEventRow).where(UsageEventRow.school_id == DRILL_SCHOOL_ID)
                              .values(school_id='deep-eval', model='web_search'))
        await session.commit()
    await engine.dispose()

    async def probe(action, rid):
        return await adapter.pico_data({'action': action, 'run_id': rid}, 'deep-eval')

    for rid in ('run-a', 'run-b', 'run-empty'):
        await adapter.post_test_debits(rid)
    for rid, n in [('run-a', 205), ('run-b', 1), ('run-empty', 0)]:
        rows = (await probe('isolated_debits', rid))['rows']
        assert len(rows) == n
        assert (await probe('isolated_debits', rid))['rows'] == rows
        events = (await probe('usage_events', rid))['events']
        assert {r['pico_event_id']: r['points'] for r in rows} == {
            e['id']: e['points'] for e in events}
    with pytest.raises(ValueError, match='school'):
        await adapter.post_test_debits('run-other')
    with pytest.raises(ValueError, match='school'):
        await probe('isolated_debits', 'run-other')
    for action in ('isolated_settle', 'isolated_debits'):
        with pytest.raises(ValueError, match='unknown probe action'):
            adapter.probe({'action': action, 'run_id': 'run-a'})
