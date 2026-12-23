"""The shipped Windows Sandbox tester profile stays as locked down as the generated one."""
from pathlib import Path
import xml.etree.ElementTree as ET

from core.qa.providers.windows_sandbox import configuration

KIT = Path(__file__).resolve().parents[3] / 'qa' / 'windows'


def _profile():
    return ET.fromstring((KIT / 'AlphaGSM-QA.wsb').read_text(encoding='ascii'))


def test_shipped_profile_disables_everything_the_generated_profile_disables():
    shipped = _profile()
    generated = ET.fromstring(configuration(r'C:\AlphaGSM-QA-Input', 4096))
    for element in generated:
        if element.text in ('Disable', 'Enable'):
            assert shipped.findtext(element.tag) == element.text, element.tag
    assert shipped.findtext('Networking') == 'Disable'


def test_only_the_results_folder_is_writable():
    folders = {item.findtext('SandboxFolder'): item.findtext('ReadOnly')
               for item in _profile().find('MappedFolders')}
    assert folders == {r'C:\QA\kit': 'true', r'C:\QA\input': 'true', r'C:\QA\results': 'false'}


def test_logon_command_runs_the_shipped_guest_script_from_the_read_only_kit():
    command = _profile().findtext('LogonCommand/Command')
    assert command == r'powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\QA\kit\Invoke-AlphaGSMQAGuest.ps1'
    assert (KIT / 'guest' / 'Invoke-AlphaGSMQAGuest.ps1').is_file()


def test_kit_scripts_are_ascii_for_windows_powershell():
    # Windows PowerShell 5.1 reads BOM-less scripts as ANSI, so non-ASCII text would be corrupted.
    for path in [*KIT.rglob('*.ps1'), KIT / 'AlphaGSM-QA.wsb']:
        path.read_bytes().decode('ascii')
