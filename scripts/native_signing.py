"""Apply reviewed native signing policy; delegate trust verification to the OS."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {f'{system}-{arch}' for system in ('linux','macos','windows') for arch in ('x86_64','aarch64')}


class SigningUnavailable(ValueError):
    """A reviewed required native signing operation is unavailable."""


class ReleasePolicy(NamedTuple):
    native_mode: str
    require_provenance: bool = True
    require_update_authentication: bool = True


def policy_for(target):
    return ReleasePolicy(policy_mode(target,release=True))


def require_native_signing(target, *, mode, provider_ready):
    if target not in TARGETS:
        raise ValueError('Unsupported native target.')
    permitted = {'windows': {'unsigned-bootstrap','signpath-required'},
                 'macos': {'unsigned-disclosed'}, 'linux': {'not-applicable'}}
    if mode not in permitted[target.split('-')[0]]:
        raise ValueError('Native signing mode does not match the target.')
    if mode == 'signpath-required' and not provider_ready:
        raise SigningUnavailable('Required native signing is unavailable; unsigned fallback is forbidden.')
    return ReleasePolicy(mode)


def read_policy():
    policy = json.loads((ROOT/'release/native-signing-policy.json').read_bytes())
    if (policy.get('schemaVersion') != 1
            or policy.get('windows',{}).get('mode') not in ('unsigned-bootstrap','signpath-required')
            or policy.get('macos',{}).get('mode') != 'unsigned-disclosed'
            or policy.get('linux',{}).get('mode') != 'not-applicable'):
        raise ValueError('Unsupported reviewed native signing policy.')
    return policy


def policy_mode(target, *, release):
    if target not in TARGETS:
        raise ValueError('Unsupported native target.')
    mode = read_policy()[target.split('-')[0]]['mode']
    if not release and target.startswith('windows-'):
        return 'unsigned-bootstrap'
    return mode


def require_signpath(policy, environment):
    publisher = policy.get('publisher')
    if not isinstance(publisher,str) or not publisher.strip() or any(c in publisher for c in '\r\n\x00'):
        raise SigningUnavailable('An approved exact native publisher identity is required.')
    names = ('SIGNPATH_API_TOKEN','SIGNPATH_ORGANIZATION_ID','SIGNPATH_PROJECT_SLUG',
             'SIGNPATH_SIGNING_POLICY_SLUG','SIGNPATH_ARTIFACT_CONFIGURATION_SLUG')
    if any(not environment.get(name,'').strip() for name in names):
        raise SigningUnavailable('Required free signing provider configuration is unavailable.')
    require_native_signing('windows-x86_64',mode='signpath-required',provider_ready=True)


def verify_windows(binary, publisher, *, expected_version, expected_architecture):
    if not publisher or any(c in publisher for c in '\r\n\x00'):
        raise ValueError('An exact approved publisher is required.')
    if (not isinstance(expected_version,str) or not re.fullmatch(r'\d+\.\d+\.\d+',expected_version)
            or expected_architecture not in ('x86_64','aarch64')):
        raise ValueError('An exact release product version and architecture are required.')
    result = subprocess.run(['pwsh','-NoProfile','-NonInteractive','-File',
                             str(ROOT/'scripts/verify-windows-release.ps1'),
                             '-ArtifactPath',str(binary),'-ExpectedPublisher',publisher,
                             '-ExpectedVersion',expected_version,'-ExpectedArchitecture',expected_architecture],
                            capture_output=True,text=True,check=False,timeout=180)
    if result.returncode:
        raise RuntimeError('Native signature verification failed.')


def receipt(binary, target, revision, *, mode, publisher=None, version=None):
    binary = Path(binary)
    if target not in TARGETS or not re.fullmatch('[0-9a-f]{40}',revision):
        raise ValueError('Invalid accepted native source identity.')
    if binary.is_symlink() or not binary.is_file():
        raise ValueError('A regular accepted executable is required.')
    provider = None
    if target.startswith('windows-'):
        if mode == 'signpath-required':
            verify_windows(binary,publisher,expected_version=version or os.environ.get('RELEASE_VERSION'),
                           expected_architecture=target.split('-')[1])
            status,provider = 'authenticode','signpath'
        elif mode == 'unsigned-bootstrap':
            status = mode
        else:
            raise ValueError('Invalid Windows signing mode.')
    elif target.startswith('macos-') and mode == 'unsigned-disclosed':
        status = mode
    elif target.startswith('linux-') and mode == 'not-applicable':
        status = mode
    else:
        raise ValueError('Native signing mode does not match the platform.')
    checksum = hashlib.sha256()
    with binary.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            checksum.update(chunk)
    return {'target':target,'revision':revision,'sha256':checksum.hexdigest(),
            'status':status,'provider':provider}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('mode','receipt','require-provider'))
    parser.add_argument('--target',required=True,choices=sorted(TARGETS))
    parser.add_argument('--release',choices=('true','false'),default='false')
    parser.add_argument('--binary',type=Path)
    parser.add_argument('--output',type=Path)
    args = parser.parse_args()
    mode = policy_mode(args.target,release=args.release=='true')
    policy = read_policy()
    if args.operation == 'mode':
        with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as output:
            output.write('mode='+mode+'\n')
    elif args.operation == 'require-provider':
        if mode != 'signpath-required':
            raise ValueError('This source has not enabled production provider signing.')
        require_signpath(policy['windows'],os.environ)
    else:
        if args.binary is None or args.output is None:
            parser.error('receipt requires --binary and --output')
        revision = subprocess.check_output(['git','rev-parse','HEAD'],text=True,cwd=ROOT).strip()
        record = receipt(args.binary,args.target,revision,mode=mode,publisher=policy['windows'].get('publisher'))
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(record,sort_keys=True)+'\n',encoding='utf-8')
        args.binary.with_name(args.binary.name+'.sha256').write_text(
            record['sha256']+'  '+args.binary.name+'\n',encoding='utf-8')


if __name__ == '__main__':
    main()
