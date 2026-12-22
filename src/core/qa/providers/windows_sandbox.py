"""Native WSB input profiles; generating XML does not prove a GUI acceptance run."""
from pathlib import PureWindowsPath
import xml.etree.ElementTree as ET


def support(edition, feature_enabled, virtualization, architecture):
    available = (edition in {'Professional', 'Enterprise', 'Education', 'ProfessionalWorkstation', 'EnterpriseS'}
                 and feature_enabled is True and virtualization is True and architecture in {'AMD64', 'ARM64'})
    return {'status': 'available' if available else 'unsupported', 'reason': 'profile-generation-only' if available else 'sandbox-prerequisites-unavailable'}


def configuration(input_folder, memory_mib, network=False):
    folder = PureWindowsPath(input_folder)
    if (not folder.is_absolute() or str(folder) == folder.anchor or len(folder.parts) < 2 or
            '..' in folder.parts or not 1024 <= memory_mib <= 16384):
        raise ValueError('dedicated-input-folder-required')
    return _render_configuration(str(folder), memory_mib, network)


def _render_configuration(input_folder, memory_mib, network=False, installer=None):
    root = ET.Element('Configuration')
    for name in ('vGPU', 'AudioInput', 'VideoInput', 'PrinterRedirection', 'ClipboardRedirection'):
        ET.SubElement(root, name).text = 'Disable'
    ET.SubElement(root, 'ProtectedClient').text = 'Enable'
    ET.SubElement(root, 'Networking').text = 'Enable' if network else 'Disable'
    ET.SubElement(root, 'MemoryInMB').text = str(memory_mib)
    mapped = ET.SubElement(ET.SubElement(root, 'MappedFolders'), 'MappedFolder')
    ET.SubElement(mapped, 'HostFolder').text = str(input_folder)
    ET.SubElement(mapped, 'SandboxFolder').text = r'C:\QA-Input'
    ET.SubElement(mapped, 'ReadOnly').text = 'true'
    if installer is not None:
        guest_installer = str(PureWindowsPath(r'C:\QA-Input') / installer)
        command = ('msiexec.exe /i "' + guest_installer + '"') if installer.lower().endswith('.msi') else '"' + guest_installer + '"'
        ET.SubElement(ET.SubElement(root, 'LogonCommand'), 'Command').text = command
    return ET.tostring(root, encoding='unicode')


def detect_support(runner=None):
    """Query Windows facts only on explicit request; imports never probe the host."""
    import json
    import subprocess
    import sys
    if sys.platform != 'win32':
        return {'status': 'unsupported', 'reason': 'windows-host-required'}
    script = r'''$ErrorActionPreference='Stop';
$edition=(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').EditionID;
$feature=(Get-CimInstance Win32_OptionalFeature -Filter "Name='Containers-DisposableClientVM'").InstallState -eq 1;
$hypervisor=(Get-CimInstance Win32_ComputerSystem).HypervisorPresent;
@{edition=$edition;feature=$feature;virtualization=$hypervisor;architecture=$env:PROCESSOR_ARCHITECTURE}|ConvertTo-Json -Compress'''
    try:
        if runner:
            value = runner(script)
        else:
            from ..process import bounded_tool
            completed = bounded_tool([_system_executable('WindowsPowerShell/v1.0/powershell.exe'), '-NoProfile', '-NonInteractive', '-Command', script], timeout=20)
            if completed.returncode:
                raise ValueError('windows-capability-evidence-unavailable')
            value = json.loads(completed.stdout)
        return support(value['edition'], value['feature'], value['virtualization'], value['architecture'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return {'status': 'unsupported', 'reason': 'windows-capability-evidence-unavailable'}


def signature_thumbprint(path):
    """Use Windows Authenticode and its maintained chain policy, with bounded output."""
    import base64
    import json
    import re
    from ..process import bounded_tool
    from core.control.errors import ControlError
    import subprocess
    encoded_path = base64.b64encode(str(path).encode('utf-8')).decode('ascii')
    script = "$ErrorActionPreference='Stop';try{" + (
        "$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + encoded_path + "'));"
        "$s=Get-AuthenticodeSignature -LiteralPath $p;"
        "@{valid=($s.Status -eq 'Valid');thumbprint=$s.SignerCertificate.Thumbprint}|ConvertTo-Json -Compress"
        "}catch{@{valid=$false;thumbprint=''}|ConvertTo-Json -Compress}")
    encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
    try:
        result = bounded_tool([_system_executable('WindowsPowerShell/v1.0/powershell.exe'), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], timeout=30)
        value = json.loads(result.stdout)
        if result.returncode or value.get('valid') is not True or not re.fullmatch(r'[0-9A-Fa-f]{40}', value.get('thumbprint', '')):
            raise ValueError('artifact-signature-denied')
        return value['thumbprint'].lower()
    except (OSError, ControlError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError('artifact-signature-denied') from error


def _system_executable(relative):
    import ctypes
    from pathlib import Path
    import sys
    if sys.platform != 'win32':
        raise ValueError('windows-host-required')
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise ValueError('sandbox-client-unavailable')
    return str(Path(buffer.value) / relative)


def launch_profile(path):
    """Invoke the OS Sandbox client, not the installer on the host."""
    import subprocess
    return subprocess.Popen([_system_executable('WindowsSandbox.exe'), str(path)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch(input_folder, artifact_name, artifact_sha256, publisher_thumbprint, memory_mib,
           network=False, profile_directory=None):
    """Launch an explicitly selected native installer; report quotas honestly as unknown."""
    import hashlib
    import os
    from pathlib import Path
    import re
    import shutil
    import uuid
    from .libvirt import hash_file, MIB
    if detect_support()['status'] != 'available':
        raise ValueError('sandbox-prerequisites-unavailable')
    valid_name = re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.(exe|msi)', artifact_name or '', flags=re.IGNORECASE)
    valid_identity = re.fullmatch(r'[0-9a-f]{64}', artifact_sha256 or '') and re.fullmatch(r'[0-9A-Fa-f]{40}', publisher_thumbprint or '')
    valid_memory = isinstance(memory_mib, int) and not isinstance(memory_mib, bool) and 1024 <= memory_mib <= 16384
    if not (valid_name and valid_identity and valid_memory):
        raise ValueError('approved-native-artifact-required')
    source = Path(input_folder)
    if source.is_symlink() or getattr(source, 'is_junction', lambda: False)():
        raise ValueError('dedicated-input-folder-required')
    source = source.resolve(strict=True)
    if {path.name for path in source.iterdir()} != {artifact_name}:
        raise ValueError('dedicated-input-folder-required')
    artifact = source / artifact_name
    # Cheap early rejection only; publisher proof is taken from the sealed snapshot below.
    hash_file(artifact, artifact_sha256, 512 * MIB)
    base = Path(profile_directory) if profile_directory else Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'AlphaGSM/QA'
    base = base.absolute()
    if any(part.is_symlink() for part in [base, *base.parents]):
        raise ValueError('private-profile-state-required')
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if len(list(base.glob('qa-native-*.json'))) >= 4:
        raise ValueError('native-profile-retention-limit')
    identifier = 'qa-native-' + uuid.uuid4().hex
    snapshot = base / (identifier + '-input')
    snapshot.mkdir(mode=0o700)
    sealed = snapshot / artifact_name
    profile = base / (identifier + '.wsb')
    record = base / (identifier + '.json')
    try:
        total, digest = 0, hashlib.sha256()
        descriptor = os.open(artifact, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(descriptor, 'rb') as origin, sealed.open('xb') as destination:
            while True:
                chunk = origin.read(MIB)
                if not chunk:
                    break
                total += len(chunk)
                if total > 512 * MIB:
                    raise ValueError('artifact-too-large')
                digest.update(chunk)
                destination.write(chunk)
        if digest.hexdigest() != artifact_sha256:
            raise ValueError('artifact-identity-mismatch')
        sealed.chmod(0o444)
        # Authenticode must judge the exact launched bytes, never the mutable original input,
        # and those bytes must still be the approved digest after the signature check.
        if signature_thumbprint(sealed).lower() != publisher_thumbprint.lower():
            raise ValueError('artifact-signature-denied')
        hash_file(sealed, artifact_sha256, 512 * MIB)
        contents = _render_configuration(str(snapshot), memory_mib, network, artifact_name)
        descriptor = os.open(profile, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            output.write(contents)
        import json
        descriptor = os.open(record, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump({'schemaVersion': 1, 'profileId': identifier, 'artifactName': artifact_name}, output)
        launch_profile(profile)
    except Exception as failure:
        # Remove each generated file independently. A cleanup error, such as a sandbox still
        # holding the installer image, must not hide why the launch was refused or failed.
        def make_writable(path):
            if path.exists():
                path.chmod(0o600)
        steps = [lambda: profile.unlink(missing_ok=True), lambda: record.unlink(missing_ok=True),
                 # This freshly generated namespace contains only our own artifact snapshot.
                 lambda: make_writable(sealed), lambda: shutil.rmtree(snapshot)]
        for step in steps:
            try:
                step()
            except OSError as cleanup_error:
                if hasattr(failure, 'add_note'):
                    failure.add_note('cleanup incomplete: ' + repr(cleanup_error))
        raise
    return {'status': 'launched', 'profileId': identifier,
            'controls': {'cpu': {'status': 'unknown'}, 'disk': {'status': 'unknown'}, 'lease': {'status': 'unknown'},
                         'memory': {'requested': memory_mib, 'status': 'requested'},
                         'mounts': {'requested': 'readonly-signed-installer', 'status': 'requested'},
                         'network': {'requested': 'enabled' if network else 'none', 'status': 'requested'}}}


def cleanup_profile(identifier, profile_directory=None):
    """Remove only this launcher-owned snapshot after the user closes Sandbox."""
    import json
    import os
    from pathlib import Path
    import re
    if not re.fullmatch(r'qa-native-[0-9a-f]{32}', identifier or ''):
        raise ValueError('native-profile-identity-required')
    base = Path(profile_directory) if profile_directory else Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'AlphaGSM/QA'
    if any(part.is_symlink() for part in [base, *base.parents]):
        raise ValueError('private-profile-state-required')
    record = base / (identifier + '.json')
    descriptor = os.open(record, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(descriptor, 'rb') as source:
        value = json.loads(source.read(4097))
    name = value.get('artifactName', '')
    if value.get('schemaVersion') != 1 or value.get('profileId') != identifier or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.(exe|msi)', name, flags=re.IGNORECASE):
        raise ValueError('native-profile-identity-required')
    snapshot = base / (identifier + '-input')
    if snapshot.is_symlink() or getattr(snapshot, 'is_junction', lambda: False)():
        raise ValueError('private-profile-state-required')
    if {path.name for path in snapshot.iterdir()} != {name}:
        raise ValueError('native-profile-files-drift')
    artifact = snapshot / name
    if not artifact.is_symlink():
        artifact.chmod(0o600)
    artifact.unlink()
    snapshot.rmdir()
    (base / (identifier + '.wsb')).unlink()
    record.unlink()
