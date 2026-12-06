"""Native Wreckfest registry capture must use a fresh selected-prefix probe."""

from types import SimpleNamespace
from pathlib import Path
import json
import shutil
import subprocess

import pytest

import utils.proton as proton
from tests.smoke_tests import wreckfestserver_workshop as module


@pytest.mark.parametrize("container", [None, "alphagsm-owned-wreckfest"])
def test_native_probe_selects_private_runtime_and_parses_only_its_new_file(tmp_path, monkeypatch, container):
    install = tmp_path / 'server'
    install.mkdir()
    (install / 'Wreckfest_x64.exe').write_bytes(b'fixture executable')
    helper = tmp_path / 'console-probe.exe'
    helper.write_bytes(b'fixture helper')
    calls = []
    monkeypatch.setattr(proton, 'wrap_command', lambda command, **options: calls.append(options) or ['wine', *command])
    native = 'Tracks:\n  crazy_2000_classic (CRAZY 2000)\n'

    def run(command, **options):
        calls.append((command, options))
        evidence = next((install / '.alphagsm/native-probes').glob('*.log'), None)
        assert evidence is None, 'Evidence must not exist before the native capture'
        windows_path = command[-1]
        relative = windows_path.replace('\\', '/').split('/.alphagsm/', 1)[1]
        (install / '.alphagsm' / relative).write_text(native)
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    result = module.capture_native_registry(install, container=container, helper_path=str(helper), runner=run)
    assert result == native
    command, options = calls[-1]
    assert options['timeout'] == 45 and options['check']
    assert command[-2].endswith('Wreckfest_x64.exe')
    if container:
        assert command[:2] == ['docker', 'exec']
        assert 'WINEPREFIX=/srv/server/.alphagsm-wineprefix' in command
        assert container in command
    else:
        assert calls[0] == {'wineprefix': str(install / '.alphagsm-wineprefix'), 'prefer_proton': True}


def test_probe_command_failure_cannot_reuse_old_registry(tmp_path):
    install = tmp_path / 'server'
    install.mkdir()
    (install / 'Wreckfest_x64.exe').write_bytes(b'fixture')
    old = install / '.alphagsm/native-probes/old.log'
    old.parent.mkdir(parents=True)
    old.write_text('Tracks:\n  crazy_2000_classic (OLD)\n')
    def fail(command, **_options):
        raise subprocess.CalledProcessError(1, command, stderr='native attach failed')
    with pytest.raises(subprocess.CalledProcessError):
        module.capture_native_registry(install, container='owned', runner=fail)
    assert old.read_text().endswith('(OLD)\n')


def test_probe_requires_a_single_installed_executable(tmp_path):
    with pytest.raises(AssertionError, match='executable'):
        module.capture_native_registry(tmp_path, container='owned')


def test_compiled_native_header_detector_accepts_only_one_prompt_in_an_exact_row(tmp_path):
    compiler = shutil.which('cc')
    if not compiler:
        pytest.skip('A C compiler is required to execute the native header detector')
    source = (Path(__file__).resolve().parents[3] /
              'src/gamemodules/wreckfestserver/console_probe.c').read_text()
    detector = source.split('static int has_tracks_header(', 1)[1].split(
        'static DWORD selected_process(', 1)[0]
    detector = 'static int has_tracks_header(' + detector
    headers = [('Tracks:', True), ('  > Tracks: ', True)]
    headers += [('Tracks:'[:index] + '>' + 'Tracks:'[index:], True) for index in range(7)]
    headers += [(header, False) for header in (
        'Trac>>ks:', '>Trac>ks:', 'trac>ks:', 'Trac>k:', 'prefix Trac>ks:',
        'Trac>ks: suffix', 'Tracks:>', 'Trac>\nks:', 'Tracks::')]
    cases = ',\n'.join('{L' + json.dumps(header) + ', ' + str(int(expected)) + '}'
                       for header, expected in headers)
    harness = tmp_path / 'header.c'
    harness.write_text('''#include <wchar.h>
#include <stdlib.h>
#include <stdio.h>
#define WIDTH 256
#define HEIGHT 4
typedef wchar_t WCHAR;
''' + detector + '''
int main(void) {
    struct {const WCHAR *header; int expected;} cases[] = {''' + cases + '''};
    unsigned int index, cell;
    for (index = 0; index < sizeof(cases) / sizeof(cases[0]); index++) {
        WCHAR buffer[WIDTH * HEIGHT];
        for (cell = 0; cell < WIDTH * HEIGHT; cell++) buffer[cell] = L' ';
        wmemcpy(buffer + WIDTH + 3, cases[index].header, wcslen(cases[index].header));
        if (has_tracks_header(buffer) != cases[index].expected) {
            fprintf(stderr, "Unexpected native header result at case %u\\n", index);
            return 1;
        }
    }
    return 0;
}
''')
    executable = tmp_path / 'header'
    subprocess.run([compiler, '-std=c99', '-Wall', '-Wextra', '-Werror', str(harness),
                    '-o', str(executable)], check=True, capture_output=True, text=True, timeout=30)
    subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=5)
