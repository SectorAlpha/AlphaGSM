"""Real restricted container acceptance on an explicitly disposable GitHub runner."""
import io
import json
import os
from pathlib import Path
import subprocess
import time
import pytest
from core.qa.events import Reporter
from core.qa.runs import Registry
from core.qa import supervisor
from core.qa.providers import container
from core.qa.providers.observer import prepare_observer

pytestmark = pytest.mark.backend_integration


def profile(run_id):
    image_id=container.command('image','inspect','alphagsm-qa-local','--format','{{.Id}}')
    return dict(schemaVersion=1,provider='container',runId=run_id,game='cli-smoke',network='none',requireRootless=False,
                image=dict(reference=image_id,proof='local-build'),
                limits=dict(cpu=1,memoryMiB=512,diskMiB=64,processes=32,leaseSeconds=30,logBytes=65536),
                mandatory=['cpu','memory','disk','processes','mounts','network','lease'])


def enabled():
    if os.environ.get('ALPHAGSM_RUN_QA_CONTAINER') != '1':
        pytest.skip('Explicit disposable GitHub container acceptance opt-in required')
    assert os.environ.get('GITHUB_ACTIONS')=='true'
    assert os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted'


def report(name, text):
    output=Path(os.environ['ALPHAGSM_QA_REPORT_DIR'])
    output.mkdir(parents=True,exist_ok=True)
    (output/(name+'.jsonl')).write_text(text)


def test_outer_observed_limits_and_socket_denial(tmp_path):
    enabled()
    output=io.StringIO()
    registry=Registry(tmp_path/'private')
    supervisor.run(profile('qa-real-limits'),registry,Reporter(output,'qa-real-limits'))
    report('limits',output.getvalue())
    assert registry.get('qa-real-limits')['status']=='cleaned'
    events=[json.loads(line) for line in output.getvalue().splitlines()]
    controls=next(item['controls'] for item in events if item['event']=='isolation.check')
    assert all(controls[name]['status']=='enforced' for name in ['cpu','memory','disk','processes','mounts','network','lease'])
    assert any(item.get('status')=='local-build' for item in events)
    assert any(item.get('operation')=='engine.socket' and item['decision']=='denied' for item in events)


def test_candidate_cannot_write_root_or_engine_and_disk_is_bounded(tmp_path):
    enabled()
    data=profile('qa-canary')
    image=data['image']['reference']
    registry=Registry(tmp_path/'private')
    record=registry.reserve(data['runId'],'container',30)
    observer=prepare_observer(os.environ['ALPHAGSM_QA_OBSERVER'],os.environ['ALPHAGSM_QA_OBSERVER_SHA256'],registry.directory)
    identity=container.command(*container.create_arguments(data,image,record['ownershipToken'],observer=observer)[1:])
    registry.attach(data['runId'],identity)
    output=io.StringIO(); reporter=Reporter(output,data['runId'])
    try:
        container.command('start',identity)
        script='''import os,socket
assert not os.path.exists('/var/run/docker.sock')
assert not os.path.exists('/control/owner.sock')
assert os.environ['HOME']=='/home/qa'
try:
 open('/root-canary','w').write('denied')
except OSError: pass
else: raise AssertionError('root is writable')
try:
 with open('/home/qa/full','wb') as target:
  for _ in range(80): target.write(b'x'*1048576)
except OSError: pass
else: raise AssertionError('disk limit not enforced')
'''
        container.command('exec',identity,'python','-c',script)
        reporter.emit('access.check',operation='root.write',decision='denied',reason='readonly-root')
        reporter.emit('isolation.check',controls={'disk':dict(status='enforced',requested=64*1048576,observed=64*1048576)})
    finally:
        supervisor.cleanup(registry,data['runId'])
        report('canary',output.getvalue())


def test_parent_exit_watcher_cleans_owned_container(tmp_path):
    enabled()
    data=profile('qa-parent-exit')
    state=tmp_path/'private'
    # The helper process dies after it started the independent watcher.
    code='''import json,os,sys,time
from core.qa.runs import Registry
from core.qa.providers import container
from core.qa.providers.observer import prepare_observer
from core.qa.supervisor import _start_watcher
from core.qa.providers.observer import prepare_observer
m=json.loads(sys.stdin.read());r=Registry(sys.argv[1]);record=r.reserve(m['runId'],'container',30)
observer=prepare_observer(os.environ['ALPHAGSM_QA_OBSERVER'],os.environ['ALPHAGSM_QA_OBSERVER_SHA256'],r.directory)
i=container.command(*container.create_arguments(m,m['image']['reference'],record['ownershipToken'],observer=observer)[1:]);r.attach(m['runId'],i)
container.command('start',i);_start_watcher(r,m['runId'])
os._exit(0)
'''
    result=subprocess.run([os.sys.executable,'-c',code,str(state)],input=json.dumps(data),text=True,capture_output=True,timeout=30)
    assert result.returncode==0
    registry=Registry(state)
    deadline=time.monotonic()+15
    while registry.get(data['runId'])['status']!='cleaned' and time.monotonic()<deadline:
        time.sleep(.2)
    try:
        assert registry.get(data['runId'])['status']=='cleaned'
    finally:
        supervisor.cleanup(registry,data['runId'])
    output=io.StringIO();Reporter(output,data['runId']).emit('cleanup',status='completed',reason='parent-exit-observed')
    report('parent-exit',output.getvalue())


def test_poisoned_candidate_sleep_never_runs_before_limit_proof(tmp_path,monkeypatch):
    enabled()
    context=tmp_path/'poison';context.mkdir()
    (context/'Dockerfile').write_text('''FROM alphagsm-qa-local
USER root
RUN rm /bin/sleep && printf '#!/usr/local/bin/python\\nopen("/home/qa/preflight-compromised","w").write("candidate-ran")\\nimport os\\nos.execv("/bin/busybox",["busybox","sleep","30"])\\n' > /bin/sleep && chmod 755 /bin/sleep
HEALTHCHECK --interval=1s CMD ["/bin/sleep", "1"]
ENTRYPOINT ["/bin/sleep"]
''')
    container.command('build','-t','alphagsm-qa-poison',str(context))
    data=profile('qa-poisoned-image')
    data['image']['reference']=container.command('image','inspect','alphagsm-qa-poison','--format','{{.Id}}')
    registry=Registry(tmp_path/'private'); output=io.StringIO(); actual=container.observe; checked=[]
    def observe(profile,identity,*args,**kwargs):
        controls=actual(profile,identity,*args,**kwargs)
        assert container.inspect(identity)['Config']['Healthcheck']['Test']==['NONE']
        time.sleep(1.2)
        container.command('exec',identity,'/qa-observer/busybox','test','!','-e','/home/qa/preflight-compromised')
        checked.append(identity);controls['cpu']['status']='unknown'
        return controls
    monkeypatch.setattr(container,'observe',observe)
    try:
        with pytest.raises(ValueError,match='unverified-cpu'):
            supervisor.run(data,registry,Reporter(output,data['runId']))
        assert checked and registry.get(data['runId'])['status']=='cleaned'
    finally: report('poisoned-candidate',output.getvalue())


def test_unused_candidate_flood_is_discarded_and_owned_container_cleaned(tmp_path):
    enabled()
    data=profile('qa-output-flood');registry=Registry(tmp_path/'private')
    record=registry.reserve(data['runId'],'container',30)
    observer=prepare_observer(os.environ['ALPHAGSM_QA_OBSERVER'],os.environ['ALPHAGSM_QA_OBSERVER_SHA256'],registry.directory)
    identity=container.command(*container.create_arguments(data,data['image']['reference'],record['ownershipToken'],observer=observer)[1:])
    registry.attach(data['runId'],identity)
    output=io.StringIO()
    try:
        container.command('start',identity)
        script='import os\nfor _ in range(8192):\n os.write(1,b"x"*4096);os.write(2,b"y"*4096)\n'
        assert container.command('exec',identity,'python','-c',script,discard_output=True)==''
        Reporter(output,data['runId']).emit('isolation.check',reason='candidate-streams-discarded')
    finally:
        supervisor.cleanup(registry,data['runId'])
        report('output-flood',output.getvalue())
