"""B1-3: isolated configuration, faults and restart evidence; no business-code changes."""
import importlib.util
import json
import re
import subprocess
import threading
from contextlib import contextmanager
from decimal import Decimal
from time import monotonic
from urllib.parse import urlparse

import httpx
import pico_deep_eval_stack as stack

spec = importlib.util.spec_from_file_location('deep_fault', stack.ROOT / 'scripts/pico-fault-upstream.py')
fault = importlib.util.module_from_spec(spec); spec.loader.exec_module(fault)
def supported(case):
    return case['id'] in {'CAP1', 'CAP2', 'CAP3', 'CAP4', 'DR1', 'DR2', 'DR3'} or case['id'] in {
        f'DF{i}_{end}' for i in range(1, 4) for end in ('RECOVER', 'EXHAUST')}
def accepts(case, status):
    return status in {'pass': {'succeeded'}, 'pause_or_fail_clean': {'paused', 'failed'},
        'fail_clean': {'failed'}, 'pass_or_fail_clean': {'succeeded', 'failed'}}[
            case.get('expected_outcome', 'pass')]
def turns(case):
    return json.loads((stack.ROOT / 'testdata/pico-ruler/R04.json').read_text())['turns'] if (
        case['id'] == 'CAP2') else case['turns']

_READ_FILE = stack._WORKSPACE_KEY + '''import httpx
from pathlib import Path
from pico_orchestrator.artifact_types import zip_with_utf8_flag
r = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/file", params={"path": sys.argv[3]},
    headers={"x-pico-runner-token": runner_token()}, timeout=5, trust_env=False)
r.raise_for_status()
sys.stdout.buffer.write(zip_with_utf8_flag(r.content) if Path(sys.argv[3]).suffix.lower()
                       == ".zip" else r.content)
'''
_LIST_OUTPUTS = stack._WORKSPACE_KEY + '''import json, httpx
r = httpx.get(f"{runner_url()}/v1/ws/{key.path()}/outputs",
    headers={"x-pico-runner-token": runner_token()}, timeout=5, trust_env=False)
r.raise_for_status()
print(json.dumps(r.json()))
'''
class StackOps:
    def __init__(self, snapshot):
        name = snapshot['stack']
        if not re.fullmatch(r'[a-z0-9-]{1,20}', name) or snapshot['base'] not in {
                f'http://127.0.0.1:{p}' for p in (18800, 18810, 18820)}:
            raise ValueError('isolated ruler stack required')
        self.api, self.base = f'ruler-{name}-api', snapshot['base']
    def _docker(self, method, path, **kw):
        with httpx.Client(transport=httpx.HTTPTransport(uds='/var/run/docker.sock'),
                          base_url='http://docker', timeout=30, trust_env=False) as client:
            r = client.request(method, path, **kw); r.raise_for_status()
            return r.json() if r.content else None
    def _inspect(self): return self._docker('GET', f'/containers/{self.api}/json')
    def _replace(self, original):
        self._docker('DELETE', f'/containers/{self.api}', params={'force': True})
        self._docker('POST', '/containers/create', params={'name': self.api}, json={
            **original['Config'], 'HostConfig': original['HostConfig']})
        self._docker('POST', f'/containers/{self.api}/start')
    def _target(self, target):
        targets = {'pico-api': ('api', 0), 'sandbox-worker': ('sb', 1), 'pi-runner': ('runner', 2)}
        if target not in targets: raise ValueError(f'unsupported restart target: {target}')
        suffix, offset = targets[target]
        return self.api.removesuffix('api') + suffix, f'http://127.0.0.1:{urlparse(self.base).port + offset}'
    def restart(self, target):
        container, _ = self._target(target)
        self._docker('POST', f'/containers/{container}/restart', params={'t': 10})
    def list_outputs(self, client, conv):
        return json.loads(subprocess.check_output(['docker', 'exec', self.api, 'python', '-c',
            _LIST_OUTPUTS, client.uid, conv], text=True, timeout=stack._remaining(client.release_by)))
    def health(self, target='pico-api'):
        _, base = self._target(target)
        deadline = monotonic() + 60
        while True:
            try:
                r = httpx.get(base + '/health', timeout=5, trust_env=False)
                r.raise_for_status()
                if r.status_code != 200: raise RuntimeError('isolated API health must be 200')
                return
            except (httpx.TransportError, httpx.HTTPStatusError, RuntimeError):
                if monotonic() >= deadline: raise
                threading.Event().wait(.1)
    def read_file(self, client, conv, name):
        return subprocess.check_output(['docker', 'exec', self.api, 'python', '-c',
            _READ_FILE, client.uid, conv, name], timeout=stack._remaining(client.release_by))

def capture_missing(ops, client, conv, paths, restored, save):
    for names in paths.values():
        for name in names:
            if name not in restored: save(ops.read_file(client, conv, 'outputs/' + str(name)))

@contextmanager
def session(case, client, e, out, stop, ops):
    if not supported(case) or case.get('restart_target'):
        yield; return
    original = ops._inspect(); server = thread = None
    config = case.get('fault_config'); uid = client.uid
    state, log = out / 'fault.json', out / 'fault.jsonl'
    env = dict(case.get('cap_env', {}))
    try:
        if config:
            state.write_text(json.dumps({**config, 'reset_token': f"{case['id']}-{uid}"}))
            log.touch(exist_ok=False)
            server = fault.make_server('127.0.0.1', 0, 'http://127.0.0.1:3000', state, log)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            env['DEEPSEEK_BASE_URL'] = f'http://127.0.0.1:{server.server_address[1]}/127.0.0.1:3000/v1'
        changed = json.loads(json.dumps(original))
        changed['Config']['Env'] = [s for s in original['Config']['Env'] if s.split('=', 1)[0] not in env] + [f'{k}={v}' for k, v in env.items()]
        ops._replace(changed); ops.health()
        yield
    finally:
        try:
            if config: state.write_text(json.dumps({'mode': 'off', 'reset_token': f'off-{uid}'}))
        finally:
            try:
                ops._replace(original); ops.health()
            except Exception:
                stop.set(); raise
            finally:
                if server:
                    server.shutdown(); server.server_close(); thread.join()
                if config:
                    e['fault_mode'] = config['mode']
                    e['fault_injected_count'] = sum(json.loads(line)['action'] == f"inject_{config['mode']}" for line in log.read_text().splitlines())

def finish(case, out, e, bills):
    events = [ev for r in json.loads((out / 'observations.json').read_text()).values() for ev in r['events']]
    for ev in events:
        kind, p = ev.get('type', ev.get('kind')), ev.get('payload', {})
        if case['id'] == 'CAP1' and kind == 'run.status' and p.get('code') == 'wall.stop':
            e.update(status='paused', stop_reason='wall.stop', error_code='wall.stop')
        if case['id'] == 'CAP2':
            if (kind == 'run.status' and p.get('code') == 'spend.stop') or kind == 'run.spend':
                e.update(status='paused', stop_reason='spend_cap', error_code='spend.stop')
            if kind == 'run.spend': e['billed_millipoints'] = p['millipoints']
    if case['id'] == 'CAP2' and 'billed_millipoints' not in e:
        e['billed_millipoints'] = float(sum(Decimal(b['points']) * 1000 for b in bills.values()))
    if case['id'] == 'CAP3':
        e['auto_continue_count'] = sum(ev.get('type', ev.get('kind')) == 'run.resume' and
            ev.get('payload', {}).get('reason') != 'api.restart' for ev in events)
    if case['id'] == 'CAP4': e['auto_resume_count'] = _resume_count(events)
    if case['id'].endswith('RECOVER'):
        e['recovered'] = e.get('fault_injected_count', 0) >= 2 and e['status'] == 'succeeded'

def _resume_count(events):
    return sum(ev.get('type', ev.get('kind')) == 'run.resume' and
               ev.get('payload', {}).get('reason') == 'api.restart' for ev in events)

@contextmanager
def restarting(case, client, conv, e, out, stop, ops, deadline):
    if not case.get('restart_target'):
        yield None; return
    target = case['restart_target']; done = threading.Event(); lock = threading.Lock(); errors = []
    e.update(restart_target=target, restart_count=0, restart_performed=False,
             service_healthy_after_restart=False)
    def runs():
        return [t['latest_run'] for t in client.monitor.tasks(conv) if t.get('latest_run')]
    def active(run): return run['status'] in {'queued', 'preparing', 'running'}
    def watch():
        try:
            while not done.is_set() and not stop.is_set() and monotonic() < deadline:
                with lock:
                    rows = runs()
                    if rows and not active(rows[-1]): return
                    if rows:
                        rid = rows[-1]['id']; count = e['restart_count']; ready = False
                        if count == 0:
                            paths = {f['path'] for f in ops.list_outputs(client, conv)['files']}
                            names = ('progress.docx', 'progress.xlsx')
                            if all('outputs/' + name in paths for name in names):
                                for name in names:
                                    raw = ops.read_file(client, conv, 'outputs/' + name)
                                    for directory in (out / 'artifacts', out / 'artifacts/turns/R01'):
                                        directory.mkdir(parents=True, exist_ok=True)
                                        (directory / name).write_bytes(raw)
                                ready = True
                        else:
                            ready = _resume_count(client.monitor.events(rid)) >= count
                        if (ready and active(client.monitor.run(rid)) and not done.is_set()
                                and not stop.is_set() and monotonic() < deadline):
                            e['restart_performed'] = True
                            ops.restart(target); e['restart_count'] += 1
                            try: ops.health(target)
                            except Exception:
                                e['service_healthy_after_restart'] = False; stop.set(); raise
                            e['service_healthy_after_restart'] = True
                            if e['restart_count'] >= case.get('restart_count', 1): return
                done.wait(.1)
        except Exception as exc:  # noqa: BLE001 — propagate monitor failures and stop the batch
            errors.append(exc); stop.set(); client.client.close()
    def follow():
        started = monotonic()
        while not stop.is_set() and monotonic() < deadline:
            with lock:
                rows = runs()
                if rows and all(r['status'] in stack._TERMINAL for r in rows):
                    return '', monotonic() - started
            done.wait(.1)
        raise TimeoutError('restart follow deadline or batch stopped')
    thread = threading.Thread(target=watch, name=f'deep-restart-{client.uid}')
    thread.start()
    try: yield follow
    finally:
        done.set(); thread.join()
        if errors: raise errors[0]
