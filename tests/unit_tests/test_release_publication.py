"""Release promotion must be explicit, complete and bound to validated source."""
import importlib.util
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import zipfile

import pytest
import yaml
from scripts import package_binary_release as package

ROOT = Path(__file__).resolve().parents[2]
REVISION = 'a' * 40
VERSION = '0.1.0'


def implementation():
    path = ROOT / 'scripts/release_publication.py'
    assert path.is_file(), 'Explicit manual publication and artifact promotion are not implemented'
    spec = importlib.util.spec_from_file_location('publication_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def artifacts(tmp_path):
    notices = tmp_path/'notices'
    notices.mkdir()
    (notices/'LICENSE.txt').write_text('upstream notice')
    source = tmp_path/'source'
    source.mkdir()
    for name in ('LICENSE','CREDITS','alphagsm.conf-template'):
        (source/name).write_text(name)
    output = tmp_path/'assets'
    output.mkdir()
    for target in sorted(package.TARGETS):
        system, arch = target.split('-')
        raw_name = f'alphagsm-{VERSION}-{system}-'+('X64' if arch=='x86_64' else 'ARM64')+('.exe' if system=='windows' else '')
        binary = output/raw_name
        binary.write_bytes(('tested native '+target).encode())
        (output/(raw_name+'.sha256')).write_text(package.digest(binary)+'  '+raw_name+'\n')
        inventory_name = raw_name.removesuffix('.exe')+'.dependencies.txt'
        (output/inventory_name).write_text('dependency==1.0\n')
        package.package(binary,VERSION,REVISION,target,output,notices,source)
    return output


def test_manual_publish_is_available_but_default_stays_build_only():
    workflow = yaml.load((ROOT/'.github/workflows/release.yml').read_text(),Loader=yaml.BaseLoader)
    publish = workflow['on']['workflow_dispatch']['inputs'].get('publish')
    assert publish and publish['type']=='boolean' and publish['default']=='false'
    assert workflow['jobs']['validate']['needs']=='version'
    assert 'stage' in workflow['jobs']['publish']['needs']


def test_intent_requires_explicit_manual_default_branch_or_matching_tag():
    module = implementation()
    common = dict(default_branch='master',revision=REVISION,on_default_history=True)
    dry = module.plan(VERSION,'workflow_dispatch','refs/heads/review',publish=False,**common)
    assert dry['publish']=='false' and dry['artifact_prefix']=='binary'
    live = module.plan(VERSION,'workflow_dispatch','refs/heads/master',publish=True,**common)
    assert live['publish']=='true' and live['tag']=='v'+VERSION and live['revision']==REVISION
    assert module.plan('v'+VERSION,'push','refs/tags/v'+VERSION,publish=False,**common)['publish']=='true'
    for event,ref,publish,history in [('workflow_dispatch','refs/heads/review',True,True),('workflow_dispatch','refs/tags/v'+VERSION,True,True),('push','refs/tags/v0.2.0',False,True),('push','refs/tags/v'+VERSION,False,False),('pull_request','refs/heads/master',True,True)]:
        with pytest.raises(ValueError):
            module.plan(VERSION,event,ref,default_branch='master',revision=REVISION,publish=publish,on_default_history=history)


@pytest.mark.parametrize('version',['../bad','1.0','01.0.0','0.1.0-rc.1','0.1.0\n','$(anything)'])
def test_invalid_release_version_is_rejected(version):
    with pytest.raises(ValueError):
        implementation().plan(version,'workflow_dispatch','refs/heads/master',default_branch='master',revision=REVISION,publish=True,on_default_history=True)


def test_all_six_original_archives_and_checksums_are_required(tmp_path):
    module = implementation()
    directory = artifacts(tmp_path)
    manifest = module.verify_assets(directory,VERSION,REVISION)
    assert len(manifest['files'])==30
    assert set(manifest['targets'])==package.TARGETS
    (directory/f'alphagsm-{VERSION}-linux-aarch64.zip').unlink()
    with pytest.raises(ValueError):
        module.verify_assets(directory,VERSION,REVISION)


@pytest.mark.parametrize('damage',['checksum','revision','extra-file','binary','zip-traversal'])
def test_invalid_or_private_artifacts_fail_before_github_writes(tmp_path,damage):
    module = implementation()
    directory = artifacts(tmp_path)
    archive = directory/f'alphagsm-{VERSION}-linux-x86_64.zip'
    if damage=='checksum':
        (directory/(archive.name+'.sha256')).write_text('0'*64+'  '+archive.name+'\n')
    elif damage=='extra-file':
        (directory/'private-profile.json').write_text('private')
    elif damage=='binary':
        (directory/f'alphagsm-{VERSION}-linux-X64').write_bytes(b'changed after acceptance')
    else:
        with zipfile.ZipFile(archive) as original:
            content = {name:original.read(name) for name in original.namelist()}
        if damage=='revision':
            record=json.loads(content['release.json']);record['revision']='b'*40
            content['release.json']=json.dumps(record).encode()
        else:
            content['../private']=b'bad'
        with zipfile.ZipFile(archive,'w') as changed:
            for name,data in content.items(): changed.writestr(name,data)
        (directory/(archive.name+'.sha256')).write_text(package.digest(archive)+'  '+archive.name+'\n')
    with pytest.raises(ValueError):
        module.verify_assets(directory,VERSION,REVISION)


class FakeGitHub:
    def __init__(self, directory):
        self.directory=directory;self.release=None;self.tag_revision=None;self.mutations=[]
        self.fail_upload=False;self.bad_download=False;self.uploaded={}
    def tag_commit(self, _tag): return self.tag_revision
    def get_release(self, _tag): return self.release
    def create_draft(self,tag,revision):
        self.mutations.append('create')
        self.release={'id':1,'draft':True,'tag_name':tag,'target_commitish':revision,'assets':[],'html_url':'https://github.com/example/repo/releases/tag/'+tag}
        return self.release
    def upload(self,tag,files):
        self.mutations.append('upload')
        if self.fail_upload: raise RuntimeError('upload failed')
        self.uploaded={path.name:path.read_bytes() for path in files}
        self.release['assets']=[{'name':path.name,'size':path.stat().st_size,'state':'uploaded'} for path in files]
    def download(self,tag,destination):
        for name,data in self.uploaded.items(): (destination/name).write_bytes(data)
        if self.bad_download: (destination/f'alphagsm-{VERSION}-linux-X64').write_bytes(b'bad')
    def publish(self,release_id):
        self.mutations.append('publish');self.release['draft']=False;return self.release


def publication(module,directory,version,revision,client):
    metadata=directory.parent/'public-proof';metadata.mkdir(exist_ok=True)
    (metadata/'release-manifest.json').write_text(json.dumps(module.release_manifest(directory,version,revision)))
    (metadata/'release-manifest.sigstore.json').write_text('fixture-proof')
    def accept(_manifest,_bundle,**_kwargs):
        return SimpleNamespace(revision=revision)
    return module.promote(directory,version,revision,client,metadata=metadata,verifier=accept)


def test_draft_is_verified_before_it_becomes_public_and_published_versions_are_immutable(tmp_path):
    module=implementation();directory=artifacts(tmp_path);client=FakeGitHub(directory)
    result=publication(module,directory,VERSION,REVISION,client)
    assert result['draft'] is False and client.mutations==['create','upload','publish']
    client.mutations.clear()
    with pytest.raises(ValueError): publication(module,directory,VERSION,REVISION,client)
    assert not client.mutations


@pytest.mark.parametrize('failure',['upload','download','wrong-tag'])
def test_failure_never_exposes_a_partial_release(tmp_path,failure):
    module=implementation();directory=artifacts(tmp_path);client=FakeGitHub(directory)
    client.fail_upload=failure=='upload';client.bad_download=failure=='download'
    if failure=='wrong-tag': client.tag_revision='b'*40
    with pytest.raises((ValueError,RuntimeError)): publication(module,directory,VERSION,REVISION,client)
    assert 'publish' not in client.mutations
    assert client.release is None or client.release['draft'] is True


def test_interrupted_draft_can_retry_without_creating_another_release(tmp_path):
    module=implementation();directory=artifacts(tmp_path);client=FakeGitHub(directory)
    client.fail_upload=True
    with pytest.raises(RuntimeError): publication(module,directory,VERSION,REVISION,client)
    client.fail_upload=False
    result=publication(module,directory,VERSION,REVISION,client)
    assert result['draft'] is False and client.mutations.count('create')==1


def test_existing_draft_must_match_source_and_expected_asset_names(tmp_path):
    module=implementation();directory=artifacts(tmp_path);client=FakeGitHub(directory)
    client.create_draft('v'+VERSION,REVISION)
    client.release['assets']=[{'name':'unrelated-private-file','size':1,'state':'uploaded'}]
    client.mutations.clear()
    with pytest.raises(ValueError): publication(module,directory,VERSION,REVISION,client)
    assert not client.mutations
    client.release['assets']=[];client.release['target_commitish']='b'*40
    with pytest.raises(ValueError): publication(module,directory,VERSION,REVISION,client)
    assert not client.mutations


def test_github_client_looks_up_drafts_then_reads_the_exact_release_id(monkeypatch):
    from subprocess import CompletedProcess
    module=implementation();client=module.GitHub('example/repo');calls=[]
    def run(args,**_kwargs):
        calls.append(args)
        return CompletedProcess(args,0,'{"apiUrl":"https://api.github.com/repos/example/repo/releases/41"}','')
    monkeypatch.setattr(module.subprocess,'run',run)
    def api(method,path,payload=None):
        calls.append((method,path,payload))
        return {'id':41,'draft':True,'tag_name':'v'+VERSION,'target_commitish':REVISION,'assets':[]}
    monkeypatch.setattr(client,'api',api)
    assert client.get_release('v'+VERSION)['id']==41
    assert calls[-1]==('GET','repos/example/repo/releases/41',None)
    assert calls[0][:3]==['gh','release','view']


def test_annotated_tag_preflight_exports_the_underlying_validated_commit(tmp_path,monkeypatch):
    import subprocess
    module=implementation()
    repository=tmp_path/'repository';repository.mkdir()
    def git(*args):
        return subprocess.check_output(['git','-C',str(repository),*args],text=True).strip()
    git('init','-b','master');git('config','user.email','qa@example.invalid');git('config','user.name','Release QA')
    (repository/'source').write_text('approved source')
    git('add','source');git('commit','-m','approved')
    revision=git('rev-parse','HEAD')
    git('update-ref','refs/remotes/origin/master',revision)
    git('tag','-a','v'+VERSION,'-m','release')
    tag_object=git('rev-parse','refs/tags/v'+VERSION)
    assert tag_object!=revision
    output=tmp_path/'outputs'
    for name,value in {'GITHUB_SHA':tag_object,'DEFAULT_BRANCH':'master','REQUEST_PUBLISH':'false','REQUESTED_VERSION':'v'+VERSION,'GITHUB_EVENT_NAME':'push','GITHUB_REF':'refs/tags/v'+VERSION,'GITHUB_OUTPUT':str(output)}.items():
        monkeypatch.setenv(name,value)
    monkeypatch.chdir(repository)
    module.preflight()
    assert 'revision='+revision+'\n' in output.read_text()
    assert 'publish=true\n' in output.read_text()


def test_publish_cli_requires_explicit_intent_before_any_github_access(monkeypatch,tmp_path):
    module=implementation()
    monkeypatch.delenv('PUBLISH_RELEASE',raising=False)
    monkeypatch.setattr(sys,'argv',
                        ['release_publication.py','publish','--directory',str(tmp_path),'--version',VERSION,'--revision',REVISION])
    with pytest.raises(ValueError,match='not explicitly enabled'):
        module.main()
