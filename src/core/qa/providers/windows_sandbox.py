"""Native WSB input profiles; generating XML does not prove a GUI acceptance run."""
from pathlib import PureWindowsPath
import xml.etree.ElementTree as ET


def support(edition, feature_enabled, virtualization, architecture):
    available = (edition in {'Professional', 'Enterprise', 'Education', 'ProfessionalWorkstation', 'EnterpriseS'}
                 and feature_enabled is True and virtualization is True and architecture in {'AMD64', 'ARM64'})
    return dict(status='available' if available else 'unsupported',
                reason='profile-generation-only' if available else 'sandbox-prerequisites-unavailable')


def configuration(input_folder, memory_mib, network=False):
    folder = PureWindowsPath(input_folder)
    if (not folder.is_absolute() or str(folder) == folder.anchor or len(folder.parts) < 2 or
            '..' in folder.parts or not 1024 <= memory_mib <= 16384):
        raise ValueError('dedicated-input-folder-required')
    root = ET.Element('Configuration')
    for name in ('vGPU', 'AudioInput', 'VideoInput', 'PrinterRedirection', 'ClipboardRedirection'):
        ET.SubElement(root, name).text = 'Disable'
    ET.SubElement(root, 'ProtectedClient').text = 'Enable'
    ET.SubElement(root, 'Networking').text = 'Enable' if network else 'Disable'
    ET.SubElement(root, 'MemoryInMB').text = str(memory_mib)
    mapped = ET.SubElement(ET.SubElement(root, 'MappedFolders'), 'MappedFolder')
    ET.SubElement(mapped, 'HostFolder').text = str(folder)
    ET.SubElement(mapped, 'SandboxFolder').text = r'C:\QA-Input'
    ET.SubElement(mapped, 'ReadOnly').text = 'true'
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
$feature=(Get-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM).State -eq 'Enabled';
$hypervisor=(Get-CimInstance Win32_ComputerSystem).HypervisorPresent;
@{edition=$edition;feature=$feature;virtualization=$hypervisor;architecture=$env:PROCESSOR_ARCHITECTURE}|ConvertTo-Json -Compress'''
    try:
        if runner:
            value = runner(script)
        else:
            completed = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                                       capture_output=True, text=True, timeout=20, check=True)
            value = json.loads(completed.stdout)
        return support(value['edition'], value['feature'], value['virtualization'], value['architecture'])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return {'status': 'unsupported', 'reason': 'windows-capability-evidence-unavailable'}
