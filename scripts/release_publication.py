#!/usr/bin/env python3
"""Validate complete native assets and promote an explicitly requested draft release."""
import argparse
import importlib.util
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

TARGETS = {f'{system}-{arch}' for system in ('linux','macos','windows') for arch in ('x86_64','aarch64')}
MAX_BYTES = 512 * 1024**2


def plan(version, event, ref, *, default_branch, revision, publish=False, on_default_history=False):
    """A manual run is dry by default; publication requires trusted source intent."""
    version = version.removeprefix('v')
    if not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)',version):
        raise ValueError('Release version must be MAJOR.MINOR.PATCH.')
    if not re.fullmatch('[0-9a-f]{40}',revision) or not isinstance(publish,bool):
        raise ValueError('Invalid source revision or publication intent.')
    tag = 'v'+version
    if event == 'push':
        if ref != 'refs/tags/'+tag:
            raise ValueError('The release tag must exactly match the requested version.')
        publish = True
    elif event == 'workflow_dispatch':
        if publish and ref != 'refs/heads/'+default_branch:
            raise ValueError('Manual publication must run from the repository default branch.')
    else:
        raise ValueError('This event cannot request a release.')
    if publish and not on_default_history:
        raise ValueError('Release source must belong to the default-branch history.')
    return {'value':version,'tag':tag,'revision':revision,'publish':str(publish).lower(),
            'artifact_prefix':'release' if publish else 'binary'}


def digest(stream):
    checksum = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024*1024), b''):
        checksum.update(chunk)
    return checksum.hexdigest()


def file_digest(path):
    with path.open('rb') as stream:
        return digest(stream)


def verify_assets(directory, version, revision):
    """Require every target, original executable, inventory and matching ZIP identity."""
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?',version) or not re.fullmatch('[0-9a-f]{40}',revision):
        raise ValueError('Invalid artifact identity.')
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Expected a regular release artifact directory.')
    expected, binaries = set(), {}
    for target in TARGETS:
        system, arch = target.split('-')
        raw = f'alphagsm-{version}-{system}-'+('X64' if arch=='x86_64' else 'ARM64')+('.exe' if system=='windows' else '')
        archive = f'alphagsm-{version}-{target}.zip'
        expected.update((raw,raw+'.sha256',raw.removesuffix('.exe')+'.dependencies.txt',archive,archive+'.sha256'))
        binaries[target] = (raw,archive)
    paths = list(directory.iterdir())
    if {path.name for path in paths} != expected or any(path.is_symlink() or not path.is_file() for path in paths):
        raise ValueError('Exactly six complete native artifact sets are required; unrelated files are forbidden.')
    files = []
    checksums = {}
    for path in sorted(paths):
        size = path.stat().st_size
        if not 0 < size <= MAX_BYTES:
            raise ValueError('Release asset size is invalid.')
        checksum = file_digest(path)
        checksums[path.name] = checksum
        files.append({'name':path.name,'size':size,'sha256':checksum})
    for target,(raw,archive_name) in binaries.items():
        for name in (raw,archive_name):
            text = (directory/(name+'.sha256')).read_text(encoding='ascii')
            if not re.fullmatch(re.escape(checksums[name])+r'\s+'+re.escape(name)+r'\n?',text):
                raise ValueError('Release checksum does not match its original asset.')
        with zipfile.ZipFile(directory/archive_name) as archive:
            entries = archive.infolist()
            names = [info.filename for info in entries]
            if len(names)>512 or len(set(name.casefold() for name in names)) != len(names):
                raise ValueError('Duplicate or excessive archive entries.')
            for info in entries:
                path = PurePosixPath(info.filename)
                if (path.is_absolute() or '..' in path.parts or '\\' in info.filename or ':' in info.filename
                        or info.is_dir() or stat.S_IFMT(info.external_attr>>16) not in (0,stat.S_IFREG)
                        or info.file_size>MAX_BYTES):
                    raise ValueError('Unsafe release archive entry.')
            if sum(info.file_size for info in entries)>768*1024**2:
                raise ValueError('Release archive expands beyond its limit.')
            executable = 'bin/alphagsm'+('.exe' if target.startswith('windows-') else '')
            required = {executable,'release.json','LICENSE','CREDITS','alphagsm.conf-template'}
            if not required <= set(names) or not any(name.startswith('notices/') for name in names):
                raise ValueError('Release archive lacks runtime or redistribution notices.')
            if archive.getinfo('release.json').file_size>16384:
                raise ValueError('Release identity is oversized.')
            record = json.loads(archive.read('release.json'))
            if (record.get('schemaVersion')!=1 or record.get('version')!=version
                    or record.get('revision')!=revision or record.get('target')!=target
                    or record.get('protocolVersion')!=1 or record.get('repository')!='SectorAlpha/AlphaGSM'
                    or record.get('sourceUrl')!='https://github.com/SectorAlpha/AlphaGSM/tree/'+revision
                    or record.get('binary')!={'path':executable,'sha256':checksums[raw]}):
                raise ValueError('Release archive does not match the validated source and executable.')
            with archive.open(executable) as stream:
                if digest(stream)!=checksums[raw]:
                    raise ValueError('Release ZIP changed the accepted executable bytes.')
    return {'schemaVersion':1,'version':version,'revision':revision,'targets':sorted(TARGETS),'files':files}


def _check_draft(release, tag, revision, expected_names):
    if (release.get('draft') is not True or release.get('tag_name')!=tag
            or release.get('target_commitish')!=revision or not isinstance(release.get('id'),int)):
        raise ValueError('Published versions are immutable; an existing draft must match this exact source.')
    names = [asset.get('name') for asset in release.get('assets',[])]
    if len(names)!=len(set(names)) or not set(names)<=expected_names:
        raise ValueError('An existing draft contains unrelated or duplicate assets.')


PROOF_NAMES = {'release-manifest.json', 'release-manifest.sigstore.json'}
MAX_METADATA = 4 * 1024**2


def native_identities(target):
    if target.startswith('windows-'):
        return {('unsigned-bootstrap',None),('authenticode','signpath')}
    if target.startswith('macos-'):
        return {('unsigned-disclosed',None),('developer-id-notarized','apple')}
    return {('not-applicable',None)}


def release_manifest(directory, version, revision, receipts=None):
    """Describe final bytes and native identity separately from provenance."""
    manifest = verify_assets(directory,version,revision)
    native = {}
    for target in sorted(TARGETS):
        status = 'unsigned-bootstrap' if target.startswith('windows-') else (
            'unsigned-disclosed' if target.startswith('macos-') else 'not-applicable')
        native[target] = {'status':status,'provider':None}
    if receipts is not None:
        entries = list(Path(receipts).iterdir())
        if {entry.name for entry in entries} != {target+'.json' for target in TARGETS}:
            raise ValueError('Exactly six native signing receipts are required.')
        files = {entry['name']:entry for entry in manifest['files']}
        for entry in entries:
            if entry.is_symlink() or not entry.is_file() or entry.stat().st_size > 16384:
                raise ValueError('Unsafe native signing receipt.')
            receipt = json.loads(entry.read_bytes()); target = entry.stem
            system,arch = target.split('-')
            name = f'alphagsm-{version}-{system}-'+('X64' if arch=='x86_64' else 'ARM64')+('.exe' if system=='windows' else '')
            if (receipt.get('target')!=target or receipt.get('revision')!=revision
                    or receipt.get('sha256')!=files[name]['sha256']
                    or (receipt.get('status'),receipt.get('provider')) not in native_identities(target)):
                raise ValueError('Native receipt differs from accepted source and binary.')
            native[target] = {key:receipt[key] for key in ('status','provider')}
            native[target]['receiptSha256'] = file_digest(entry)
    manifest['nativeSigning'] = native
    return manifest


def _consumer_verifier():
    path = Path(__file__).resolve().parents[1]/'src/core/release_trust.py'
    spec = importlib.util.spec_from_file_location('alphagsm_publication_trust',path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.verify_release_manifest


def verify_release_set(directory, metadata, version, revision, *, verifier=None):
    """Authenticate proof before accepting inventory or native status."""
    metadata = Path(metadata)
    entries = list(metadata.iterdir())
    if (metadata.is_symlink() or {entry.name for entry in entries}!=PROOF_NAMES
            or any(entry.is_symlink() or not entry.is_file() or not 0<entry.stat().st_size<=MAX_METADATA for entry in entries)):
        raise ValueError('Exactly the bounded public manifest and proof metadata are required.')
    raw = (metadata/'release-manifest.json').read_bytes()
    bundle = (metadata/'release-manifest.sigstore.json').read_bytes()
    verified = (verifier or _consumer_verifier())(raw,bundle,expected_version=version,expected_target='linux-x86_64')
    if verified.revision!=revision:
        raise ValueError('Authenticated manifest source revision differs from validated source.')
    record = json.loads(raw)
    inventory = verify_assets(directory,version,revision)
    if any(record.get(key)!=value for key,value in inventory.items()):
        raise ValueError('Authenticated manifest differs from original inventory.')
    native = record.get('nativeSigning')
    if not isinstance(native,dict) or set(native)!=TARGETS:
        raise ValueError('Release manifest lacks complete native signing disclosure.')
    for target,identity in native.items():
        if not isinstance(identity,dict) or (identity.get('status'),identity.get('provider')) not in native_identities(target):
            raise ValueError('Invalid native signing disclosure.')
    return record


def promote(directory, version, revision, client, *, metadata=None, verifier=None):
    """Keep draft private until both original bytes and public proof verify."""
    if metadata is None:
        raise ValueError('Public release proof metadata is required before publication.')
    manifest = verify_release_set(directory,metadata,version,revision,verifier=verifier)
    metadata = Path(metadata)
    paths = {entry['name']:Path(directory)/entry['name'] for entry in manifest['files']}
    paths.update({name:metadata/name for name in PROOF_NAMES})
    hashes = {name:file_digest(path) for name,path in paths.items()}
    names = set(paths); tag = 'v'+version
    target = client.tag_commit(tag)
    if target is not None and target!=revision:
        raise ValueError('The version tag already identifies another commit.')
    release = client.get_release(tag)
    if release is None:
        release = client.create_draft(tag,revision)
    _check_draft(release,tag,revision,names)
    client.upload(tag,[paths[name] for name in sorted(names)])
    release = client.get_release(tag)
    _check_draft(release,tag,revision,names)
    remote = release.get('assets',[])
    if ({asset.get('name') for asset in remote}!=names
            or any(asset.get('state')!='uploaded' for asset in remote)
            or {asset['name']:asset.get('size') for asset in remote}!={name:path.stat().st_size for name,path in paths.items()}):
        raise ValueError('The draft upload is incomplete.')
    with tempfile.TemporaryDirectory(prefix='alphagsm-release-verify-') as temporary:
        root = Path(temporary)
        downloaded = root/'downloaded';downloaded.mkdir()
        client.download(tag,downloaded)
        entries = list(downloaded.iterdir())
        if ({path.name for path in entries}!=names
                or any(path.is_symlink() or not path.is_file() or path.stat().st_size!=paths[path.name].stat().st_size for path in entries)):
            raise ValueError('Downloaded draft differs from expected release set.')
        if any(file_digest(path)!=hashes[path.name] for path in entries):
            raise ValueError('Uploaded bytes differ from validated assets.')
        payload = root/'payload';payload.mkdir()
        proof = root/'proof';proof.mkdir()
        for path in entries:
            path.rename((proof if path.name in PROOF_NAMES else payload)/path.name)
        if verify_release_set(payload,proof,version,revision,verifier=verifier)!=manifest:
            raise ValueError('Uploaded proof differs from validated source.')
    target = client.tag_commit(tag)
    if target is not None and target!=revision:
        raise ValueError('The version tag changed during release upload.')
    return client.publish(release['id'])


class GitHub:
    """Use the established GitHub CLI; authentication remains in GH_TOKEN."""
    def __init__(self, repository):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repository):
            raise ValueError('Invalid GitHub repository.')
        self.repository = repository
        self.base = 'repos/'+repository

    def api(self, method, path, payload=None):
        args = ['gh','api','--method',method,path]
        if payload is not None:
            args.extend(['--input','-'])
        result = subprocess.run(args,input=json.dumps(payload) if payload is not None else None,
                                capture_output=True,text=True,check=False,timeout=120)
        try:
            value = json.loads(result.stdout)
        except ValueError as error:
            raise RuntimeError('GitHub returned an invalid release response.') from error
        if result.returncode:
            if 'HTTP 404' in result.stderr and isinstance(value,dict) and value.get('message')=='Not Found':
                return None
            raise RuntimeError('GitHub release request failed.')
        return value

    def tag_commit(self,tag):
        reference = self.api('GET',self.base+'/git/ref/tags/'+tag)
        if reference is None:
            return None
        value = self.api('GET',self.base+'/commits/'+tag)
        return value['sha']

    def get_release(self,tag):
        # The REST by-tag endpoint cannot discover pending draft tags. GitHub CLI
        # performs its established GraphQL draft lookup, then we read the exact ID.
        result = subprocess.run(['gh','release','view',tag,'--repo',self.repository,'--json','apiUrl'],
                                capture_output=True,text=True,check=False,timeout=120)
        if result.returncode:
            if 'release not found' in result.stderr.lower():
                return None
            raise RuntimeError('GitHub draft lookup failed.')
        try:
            value = json.loads(result.stdout)
            match = re.fullmatch(re.escape('https://api.github.com/'+self.base)+r'/releases/([1-9][0-9]*)',value['apiUrl'])
            if not match:
                raise ValueError()
        except (ValueError,TypeError,KeyError) as error:
            raise RuntimeError('GitHub returned an invalid draft identity.') from error
        return self.api('GET',self.base+'/releases/'+match[1])

    def create_draft(self,tag,revision):
        return self.api('POST',self.base+'/releases',{'tag_name':tag,'target_commitish':revision,
                        'name':'AlphaGSM '+tag,'draft':True,'prerelease':False,
                        'body':'Standalone Linux, Windows and macOS binaries on x64 and ARM64. Includes tested executables, configuration and redistribution notices. SHA-256 sidecars and build provenance identify the assets. Platform signing is applied when configured; otherwise binaries are unsigned. macOS downloads are not signed with Apple Developer ID or notarized during bootstrap. Windows lacks Authenticode until free signing enrollment. The authenticated manifest records native signing status separately from provenance.'})

    def upload(self,tag,files):
        self._command(['gh','release','upload',tag,*map(str,files),'--repo',self.repository,'--clobber'])

    def download(self,tag,destination):
        self._command(['gh','release','download',tag,'--repo',self.repository,'--dir',str(destination),'--clobber'])

    @staticmethod
    def _command(args):
        result = subprocess.run(args,capture_output=True,text=True,check=False,timeout=600)
        if result.returncode:
            raise RuntimeError('GitHub release asset transfer failed.')

    def publish(self,release_id):
        return self.api('PATCH',self.base+'/releases/'+str(release_id),{'draft':False,'prerelease':False,'make_latest':'true'})


def preflight():
    event_revision = os.environ['GITHUB_SHA']
    if not re.fullmatch('[0-9a-f]{40}',event_revision):
        raise ValueError('Invalid workflow revision.')
    revision = subprocess.check_output(['git','rev-parse',event_revision+'^{commit}'],text=True).strip()
    actual = subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()
    if actual!=revision:
        raise ValueError('Checked-out source does not match the workflow revision.')
    default = os.environ['DEFAULT_BRANCH']
    history = subprocess.run(['git','merge-base','--is-ancestor',revision,'origin/'+default],check=False).returncode==0
    flag = os.environ.get('REQUEST_PUBLISH','false')
    if flag not in ('true','false',''):
        raise ValueError('Publication input must be an explicit boolean.')
    result = plan(os.environ['REQUESTED_VERSION'],os.environ['GITHUB_EVENT_NAME'],os.environ['GITHUB_REF'],
                  default_branch=default,revision=revision,publish=flag=='true',on_default_history=history)
    if result['publish']=='true' and os.environ['GITHUB_EVENT_NAME']=='push':
        target = subprocess.check_output(['git','rev-parse',os.environ['GITHUB_REF']+'^{commit}'],text=True).strip()
        if target!=revision:
            raise ValueError('Release tag and workflow source differ.')
    with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as output:
        output.writelines(f'{key}={value}\n' for key,value in result.items())
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command',required=True)
    sub.add_parser('plan')
    for operation in ('verify','publish'):
        child = sub.add_parser(operation)
        child.add_argument('--directory',type=Path,required=True)
        child.add_argument('--version',required=True)
        child.add_argument('--revision',required=True)
        if operation=='verify':
            child.add_argument('--manifest',type=Path,required=True)
            child.add_argument('--receipts',type=Path)
        else:
            child.add_argument('--metadata',type=Path)
    args = parser.parse_args()
    if args.command=='plan':
        preflight()
    elif args.command=='verify':
        manifest = release_manifest(args.directory,args.version,args.revision,args.receipts)
        args.manifest.write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf-8')
        print('Verified all six native targets and '+str(len(manifest['files']))+' original assets.')
    else:
        # The workflow is the publishing authority; this command also checks its intent.
        if os.environ.get('PUBLISH_RELEASE')!='true':
            raise ValueError('Publication was not explicitly enabled by release preflight.')
        result = promote(args.directory,args.version,args.revision,GitHub(os.environ['GITHUB_REPOSITORY']),metadata=args.metadata)
        if result.get('draft') is not False:
            raise RuntimeError('GitHub did not publish the verified release.')
        print(result['html_url'])


if __name__=='__main__':
    main()
