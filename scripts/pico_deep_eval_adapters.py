"""Drill-only CLI adapters and the isolated ruler stack's test debit probe."""
import argparse
import inspect
import json
import os
import signal
import subprocess
import sys

from pico_deep_eval_edu import DRILL_SCHOOL_ID
from pico_deep_eval_edu_live import _events


def required(body, name):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'missing {name}')
    return value


def ids(body, name):
    value = body.get(name)
    if not isinstance(value, list) or any(not isinstance(s, str) or not s for s in value):
        raise ValueError(f'missing or invalid {name}')
    return value


async def pico_data(request, school):
    """Runs inside the API image: existing ORM/usage meter and scoped sidecar clients."""
    import json
    from pathlib import Path
    from types import SimpleNamespace

    import httpx
    from app.db import EventRow, RunRow, TaskRow, _sqlite_base_dir
    from app.settings import get_settings
    from app.usage_ledger import list_usage_events_for_run, usage_event_dict
    from pico_orchestrator.gateway import ToolError
    from pico_orchestrator.sandbox_sidecar import sidecar_json
    from pico_orchestrator.true_pi.runner import WorkspaceKey, runner_token, runner_url
    from sqlalchemy import select
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    # Do not call init_db: that creates/migrates tables. Open the same file read-only.
    url = make_url(get_settings().pico_database_url)
    path = Path(url.database).expanduser()
    if not path.is_absolute():
        path = _sqlite_base_dir() / path
    url = url.set(drivername='sqlite+aiosqlite', database=f'file:{path}',
                  query={**url.query, 'mode': 'ro', 'uri': 'true'})
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            action = request['action']
            if action in {'usage_events', 'isolated_settle', 'isolated_debits'}:
                run = await session.get(RunRow, request['run_id'])
                task = await session.get(TaskRow, run.task_id) if run is not None else None
                if task is None or task.school_id != school:
                    raise ValueError('run does not belong to drill school')
                if action != 'usage_events':
                    # Only the throwaway stack runs this consumer. The E CLI does
                    # not expose either action. Pico's own database stays read-only.
                    import sqlite3
                    from contextlib import closing
                    from decimal import Decimal

                    from app.usage_ledger import export_usage_events

                    if school != 'deep-eval':
                        raise ValueError('isolated stack required')
                    journal = path.with_name('deep-eval-debits.sqlite')
                    scope = school, task.membership_id, run.id
                    if action == 'isolated_debits':
                        with closing(sqlite3.connect(f'{journal.as_uri()}?mode=ro', uri=True)) as db:
                            rows = db.execute(
                                'SELECT pico_event_id, points FROM debits '
                                'WHERE school_id=? AND membership_id=? AND run_id=?', scope)
                            return {'rows': [{'pico_event_id': key, 'points': amount}
                                             for key, amount in rows]}

                    # Consume the released member charges once, independently of
                    # the usage probe. Keep duplicate postings visible to the checker.
                    cursor = {'since': run.created_at.isoformat()}
                    charges = []
                    while cursor:
                        page = await export_usage_events(session, school_id=school, **cursor)
                        for event in page['events']:
                            if (event['run_id'] == run.id and event['membership_id'] == task.membership_id
                                    and event['extra']['bill_to'] == 'member'
                                    and event['points'] is not None and Decimal(event['points']) > 0):
                                charges.append((*scope, event['id'], event['points']))
                        cursor = page['next']
                    with closing(sqlite3.connect(journal)) as db, db:
                        db.execute('CREATE TABLE IF NOT EXISTS debits (school_id TEXT, '
                                   'membership_id TEXT, run_id TEXT, pico_event_id TEXT, points TEXT)')
                        db.executemany('INSERT INTO debits VALUES (?, ?, ?, ?, ?)', charges)
                    return {}
                principal = SimpleNamespace(school_id=school, membership_id=task.membership_id,
                                            scopes=[])
                rows = await list_usage_events_for_run(session, principal, run.id)
                fields = ('id', 'kind', 'points', 'tokens_unknown', 'estimated')
                events = (usage_event_dict(row, run.status) for row in rows)
                return {'events': [{k: body[k] for k in fields} for body in events]}
            tasks = list((await session.scalars(select(TaskRow).where(
                TaskRow.conversation_id == request['conversation_id']))).all())
            if (not tasks or any(t.school_id != school for t in tasks)
                    or len({t.membership_id for t in tasks}) != 1):
                raise ValueError('conversation does not belong to one drill school member')
            member = tasks[0].membership_id
            runs = list((await session.scalars(select(RunRow).where(
                RunRow.task_id.in_([t.id for t in tasks])))).all())
            if 'run_id' in request and request['run_id'] not in {r.id for r in runs}:
                raise ValueError('run does not belong to conversation')
            if request['action'] == 'close_sandbox':
                events = (await session.scalars(select(EventRow).where(
                    EventRow.run_id.in_([r.id for r in runs]),
                    EventRow.type == 'sandbox.session'))).all()
                known = {json.loads(e.payload_json)['session_id'] for e in events}
                if not set(request['session_ids']) <= known:
                    raise ValueError('session does not belong to drill conversation')
    finally:
        await engine.dispose()
    if request['action'] == 'close_sandbox':
        params = {'school_id': school, 'membership_id': member}
        result = {}
        for sid in request['session_ids']:
            path = f'/v1/internal/sessions/{sid}'
            try:
                await sidecar_json('POST', path + '/destroy', params=params)
            except ToolError as exc:
                if exc.code != 'sandbox.session_not_found':
                    raise
            try:
                await sidecar_json('GET', path, params=params)
            except ToolError as exc:
                if exc.code != 'sandbox.session_not_found':
                    raise
            else:
                raise RuntimeError('sandbox session still present after close')
            result[sid] = {'absent': True}
        return result
    key = WorkspaceKey.for_run(school_id=school, membership_id=member,
                               conversation_id=request['conversation_id'], run_id='probe').path()
    if not runner_url() or not runner_token():
        raise ValueError('runner URL/token missing from API environment')
    async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
        response = await client.get(f'{runner_url()}/v1/ws/{key}/outputs',
            params={'idle_only': True}, headers={'x-pico-runner-token': runner_token()})
        if response.status_code == 409:
            if response.json()['code'] != 'runner.workspace_busy':
                raise ValueError('unexpected workspace conflict')
        else:
            response.raise_for_status()
            if response.json()['truncated']:
                raise ValueError('workspace output list truncated')
    return {'workspace_key': key, 'workspace': {'idle': response.status_code == 200}}


def command(args, *, input=None):
    result = subprocess.run(args, input=input, text=True, capture_output=True,
                            timeout=25, check=False)
    if result.returncode:
        # Do not echo command/env/URLs or remote tracebacks with credentials.
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode}): {result.stderr.strip()}')
    return result.stdout


def read_pico(request):
    container = required(os.environ, 'PICO_DEEP_EVAL_API_CONTAINER')
    source = ('import asyncio, json, sys\n'
              "sys.path[:0] = ['services/api', 'services/orchestrator', 'services']\n"
              + inspect.getsource(pico_data)
              + '\ntry:\n    print(json.dumps(asyncio.run(asyncio.wait_for('
              + f'pico_data(json.load(sys.stdin), {DRILL_SCHOOL_ID!r}), timeout=20))))'
              + '\nexcept Exception as exc:\n'
              + '    reason = str(exc) if type(exc) is ValueError else getattr(exc, "code", type(exc).__name__)\n'
              + '    print("Pico source failed: " + reason, file=sys.stderr)\n    sys.exit(1)')
    return json.loads(command(['docker', 'exec', '-i', container, 'python', '-c', source],
                              input=json.dumps(request)))


def container_runs(key):
    """Same pico.ws label + /workspace mount probe as _StackPico.container_runs."""
    boxes = command(['docker', 'ps', '-aq', '--filter', 'label=pico.ws=1']).split()
    found = {}
    for box in boxes:
        try:
            raw = command(['docker', 'inspect', box])
        except RuntimeError:
            if command(['docker', 'ps', '-aq', '--filter', f'id={box}']).strip():
                raise
            continue  # swallow-ok: Docker confirms this container has already disappeared
        row, = json.loads(raw)
        if any(m['Destination'] == '/workspace' and m['Source'].endswith('/' + key)
               for m in row['Mounts']):
            found[row['Id']] = row['Config']['Labels']['pico.ws.run']
    return found


def probe(request):
    action = required(request, 'action')
    if action not in {'usage_events', 'residuals', 'lifecycle_state', 'close_sandbox'}:
        raise ValueError('unknown probe action')
    if action in {'usage_events', 'residuals'}:
        required(request, 'run_id')
    if action != 'usage_events':
        required(request, 'conversation_id')
    if action == 'close_sandbox':
        ids(request, 'session_ids')
    body = read_pico(request)
    if action == 'usage_events':
        return {'events': _events(body)}
    if action == 'close_sandbox':
        return body
    containers = container_runs(body['workspace_key'])
    workspace = body['workspace']
    if action == 'lifecycle_state':
        return {'containers': containers, 'workspace': workspace}
    return {'residual_containers_after_stop': len(containers),
            'residual_locks_after_stop': int(not workspace['idle']),
            'workspace_idle': workspace['idle']}


def ledger(request):
    if required(request, 'school_id') != DRILL_SCHOOL_ID:
        raise ValueError('ledger requires drill school_id')
    run_id = required(request, 'run_id')
    event_ids = ids(request, 'pico_event_ids')
    # edu has no run_id column. Confirm membership in the run's original event set first.
    events = probe({'action': 'usage_events', 'run_id': run_id})['events']
    if not set(event_ids) <= {e['id'] for e in events}:
        raise ValueError('pico_event_ids do not belong to drill run')
    import psycopg

    with psycopg.connect(required(os.environ, 'PICO_DEEP_EVAL_EDU_DSN'), connect_timeout=5,
            options='-c default_transaction_read_only=on -c statement_timeout=5000') as conn:
        rows = conn.execute(
            "SELECT pico_event_id, points::text FROM public.pico_wallet_ledger "
            "WHERE kind='debit' AND billed_to='member' "
            "AND school_id=%s AND pico_event_id=ANY(%s)",
            (DRILL_SCHOOL_ID, event_ids)).fetchall()
    return {'rows': [{'pico_event_id': event_id, 'points': points}
                     for event_id, points in rows]}


def timed_out(signum, frame):
    raise TimeoutError('adapter deadline exceeded')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['probe', 'ledger'])
    args = parser.parse_args()
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(27)
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise ValueError('stdin must be a JSON object')  # noqa: TRY004 — external JSON protocol
        result = probe(request) if args.mode == 'probe' else ledger(request)
        print(json.dumps(result))
    except (ValueError, KeyError) as exc:
        print(f'adapter input/data error: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f'adapter failed: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — CLI boundary reports failure without secrets
        print(f'adapter failed: {type(exc).__name__}: transport/query/timeout error',
              file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    return 0


if __name__ == '__main__':
    sys.exit(main())
