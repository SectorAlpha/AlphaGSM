"""Real broker and isolated client acceptance, executed only in GitHub Actions."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.backend_integration


def cli():
    binary = os.environ.get('ALPHAGSM_CONTROL_EXECUTABLE')
    return [binary] if binary else [sys.executable, str(ROOT / 'alphagsm')]


def docker(*args):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, 'Docker acceptance operation failed'
    return result.stdout.strip()


def request(path, operation, params=None, profile=None, env=None):
    value = dict(protocolVersion=1, operation=operation, params=params or {})
    if profile:
        value.update(profile)
    result = subprocess.run([*cli(), 'control', 'request', '--socket', str(path)],
                            input=json.dumps(value)+'\n', capture_output=True, text=True,
                            timeout=75, env=env)
    assert result.stdout, 'Control request returned no protocol record'
    return json.loads(result.stdout)


class Daemon:
    def __init__(self, state, env=None):
        # Linux AF_UNIX paths are limited to 108 bytes; test names are longer.
        self.state = Path(tempfile.mkdtemp(prefix="ctl-", dir=os.environ["ALPHAGSM_WORK_DIR"]))
        self.env, self.child = env, None
        self.start()

    @property
    def owner(self):
        return self.state / 'owner.sock'

    @property
    def delegated(self):
        return self.state / 'clients' / 'control.sock'

    def start(self):
        self.child = subprocess.Popen([*cli(), 'control', 'serve', '--state', str(self.state)],
                                      env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic()+15
        while time.monotonic() < deadline:
            if self.child.poll() is not None:
                pytest.fail('Node broker startup failed: '+self.child.stdout.read().decode(errors='replace'))
            try:
                if request(self.owner, 'capabilities', env=self.env).get('ok'):
                    return
            except (OSError, ValueError, AssertionError):
                pass
            time.sleep(.1)
        pytest.fail('Node broker did not become ready')

    def close(self, crash=False):
        if self.child and self.child.poll() is None:
            (self.child.kill if crash else self.child.terminate)()
            self.child.wait(timeout=15)


def accepted(daemon, operation, params=None, profile=None):
    result = request(daemon.delegated if profile else daemon.owner, operation, params, profile, daemon.env)
    assert result.get('ok') is True, 'Authorized control operation failed'
    payload = result['result']
    if operation == 'client.create' and os.environ.get('GITHUB_ACTIONS') == 'true':
        sys.__stdout__.write('::add-mask::'+payload['credential']+'\n')
        sys.__stdout__.flush()
    return payload


def wait_job(daemon, job, profile):
    deadline = time.monotonic()+180
    while time.monotonic() < deadline:
        current = accepted(daemon, 'job.get', {'jobId': job['id']}, profile)
        if current['status'] in ('completed', 'failed'):
            assert current['status'] == 'completed', 'Accepted lifecycle operation failed'
            return
        time.sleep(.1)
    pytest.fail('Accepted lifecycle operation timed out')


def test_isolated_client_container_and_live_revocation(tmp_path, lifecycle):
    lifecycle.require_backend_opt_in()
    image = 'python:3.12-alpine'
    docker('pull', image)
    ids = [docker('run','-d',image,'python','-u','-c',
                  'import time,sys\nwhile True:\n print("stdout");print("stderr",file=sys.stderr);time.sleep(.2)') for _ in range(2)]
    daemon = Daemon(tmp_path/'private')
    try:
        a = accepted(daemon,'resource.adopt',{'name':'Allowed','containerId':ids[0]})
        b = accepted(daemon,'resource.adopt',{'name':'Other','containerId':ids[1]})
        profile = accepted(daemon,'client.create',{'name':'Operator'})
        grant = accepted(daemon,'grant.issue',{'recipient':profile['clientId'],'resources':[a['id']],
                         'actions':['status','logs','stop','start','restart'],'expiresAt':time.time()+900,
                         'canDelegate':True,'depth':3})
        script = '''import json,socket,sys,os
v=json.load(sys.stdin)
assert not os.path.exists('/var/run/docker.sock')
assert not os.path.exists('/control/registry.sqlite3')
s=socket.socket(socket.AF_UNIX);s.connect('/control/control.sock')
s.sendall(json.dumps(v).encode()+b'\\n')
print(s.makefile().readline().strip())
'''
        params = {'resourceId':a['id'],'grantId':grant['id']}
        payload = dict(protocolVersion=1,operation='server.status',params=params,**profile)
        result = subprocess.run(['docker','run','--rm','-i','--network','none','--user',str(os.getuid()),
                                 '--mount',f'type=bind,src={daemon.delegated.parent},dst=/control,readonly',
                                 image,'python','-c',script],input=json.dumps(payload),capture_output=True,text=True,timeout=30)
        assert result.returncode == 0, 'Isolated container client failed'
        assert json.loads(result.stdout)['result']['running'] is True
        assert request(daemon.delegated,'server.stop',dict(params,resourceId=b['id']),profile)['ok'] is False
        assert request(daemon.delegated,'server.exec',dict(params,command=['sh']),profile)['ok'] is False
        logs = accepted(daemon,'server.logs',params,profile)['text']
        assert 'stdout' in logs and 'stderr' in logs
        for action in ('stop','start','restart'):
            wait_job(daemon,accepted(daemon,'server.'+action,params,profile),profile)
            assert docker('inspect','-f','{{.Id}}',ids[0]) == ids[0]
            assert docker('inspect','-f','{{.State.Running}}',ids[1]) == 'true'
        child_profile = accepted(daemon,'client.create',{'name':'Narrow child'})
        child = accepted(daemon,'grant.issue',{'recipient':child_profile['clientId'],'resources':[a['id']],
                         'actions':['status'],'expiresAt':time.time()+300,'parentId':grant['id'],'depth':1},profile)
        connection = socket.socket(socket.AF_UNIX)
        connection.settimeout(6)
        connection.connect(str(daemon.delegated))
        connection.sendall((json.dumps(dict(operation='logs.follow',params=params,**profile))+'\n').encode())
        source = connection.makefile('rb')
        assert json.loads(source.readline())['event'] == 'connected'
        events = []
        def consume():
            try:
                for line in source:
                    events.append(json.loads(line))
            finally:
                source.close()
        reader = threading.Thread(target=consume)
        reader.start()
        accepted(daemon,'grant.revoke',{'grantId':grant['id']})
        reader.join(5)
        assert not reader.is_alive(), 'Revoked stream exceeded five seconds'
        connection.close()
        assert any(record.get('ok') is False for record in events)
        assert request(daemon.delegated,'server.status',dict(params,grantId=child['id']),child_profile)['ok'] is False
        daemon.close(crash=True)
        daemon.start()
        assert request(daemon.delegated,'server.status',params,profile)['ok'] is False
    finally:
        daemon.close()
        for identity in ids:
            subprocess.run(['docker','rm','-f',identity],capture_output=True,timeout=30)


def test_managed_mumble_recreates_only_approved_runtime(tmp_path, lifecycle):
    lifecycle.require_backend_opt_in()
    home = tmp_path/'home'
    home.mkdir()
    config = tmp_path/'alphagsm.conf'
    lifecycle.write_config(config,home,'Delegated#','subprocess',runtime_backend='docker')
    env = lifecycle.alphagsm_env(config)
    name, image = 'delegated-mumble', 'alphagsm-delegation-simple-tcp:ci'
    docker('build','-t',image,str(ROOT/'docker'/'simple-tcp'))
    lifecycle.run_and_assert_ok(env,name,'create','mumbleserver')
    lifecycle.run_and_assert_ok(env,name,'set','image',image)
    port = lifecycle.pick_free_tcp_port()
    lifecycle.run_and_assert_ok(env,name,'setup','-n',str(port),str(tmp_path/'server'))
    daemon = Daemon(tmp_path/'private',env)
    try:
        resource = accepted(daemon,'resource.register',{'serverName':name})
        profile = accepted(daemon,'client.create',{'name':'Game operator'})
        grant = accepted(daemon,'grant.issue',{'recipient':profile['clientId'],'resources':[resource['id']],
                         'actions':['start','stop','restart','status'],'expiresAt':time.time()+900})
        params = {'resourceId':resource['id'],'grantId':grant['id']}
        wait_job(daemon,accepted(daemon,'server.start',params,profile),profile)
        first = accepted(daemon,'server.status',params,profile)
        assert first['running'] is True
        lifecycle.wait_for_tcp_open('127.0.0.1',port,90)
        wait_job(daemon,accepted(daemon,'server.stop',params,profile),profile)
        assert accepted(daemon,'server.status',params,profile)['containerId'] is None
        wait_job(daemon,accepted(daemon,'server.start',params,profile),profile)
        second = accepted(daemon,'server.status',params,profile)
        assert second['running'] and second['containerId'] != first['containerId']
        wait_job(daemon,accepted(daemon,'server.restart',params,profile),profile)
        assert accepted(daemon,'server.status',params,profile)['running'] is True
    finally:
        daemon.close()
        subprocess.run(['docker','rm','-f','alphagsm-'+name],capture_output=True,timeout=30)
