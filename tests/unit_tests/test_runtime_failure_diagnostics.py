"""Bounded, read-only evidence for Docker startup stalls."""

import importlib
import json
import re
import subprocess
from pathlib import Path

import pytest


def _helpers():
    return importlib.import_module("tests.integration_tests.runtime_diagnostics")


def test_process_probe_captures_wait_state_without_command_or_environment(tmp_path):
    helpers = _helpers()
    proc = tmp_path / "proc"
    process = proc / "31"
    (process / "fd").mkdir(parents=True)
    (process / "task" / "32").mkdir(parents=True)
    (process / "comm").write_text("srcds_linux\n")
    (process / "status").write_text("Name:\tsrcds_linux\nState:\tS (sleeping)\nUid:\t1001\t1001\t1001\t1001\n")
    (process / "wchan").write_text("futex_wait_queue")
    (process / "task" / "32" / "wchan").write_text("pipe_read")
    (process / "fd" / "0").symlink_to("/tmp/alphagsm-console.fifo")
    (process / "cmdline").write_bytes(b"srcds\0password=never-read\0")
    (process / "environ").write_bytes(b"TOKEN=never-read\0")
    result = helpers.collect_process_diagnostics(proc_root=proc, home_roots=[])

    row = result["processes"][0]
    assert row["comm"] == "srcds_linux"
    assert row["wchan"] == "futex_wait_queue"
    assert row["stdin"] == "/tmp/alphagsm-console.fifo"
    assert row["threads"] == [{"tid": 32, "wchan": "pipe_read"}]
    assert "never-read" not in json.dumps(result)


def test_process_probe_retains_only_allowlisted_numeric_port_arguments(tmp_path):
    process = tmp_path / "31"
    process.mkdir()
    (process / "cmdline").write_bytes(
        b"server\0-StatusPort=26984\0-QueryPort=27015\0+server.port\00007777\0"
        b"+server.queryport\0never-read\0-password=never-read\0-port=65536\0"
    )
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path, home_roots=[])
    assert result["processes"][0]["port_arguments"] == [
        {"option": "-statusport", "port": 26984},
        {"option": "-queryport", "port": 27015},
        {"option": "+server.port", "port": 7777},
    ]
    assert "never-read" not in json.dumps(result)


def test_process_probe_bounds_logs_and_ignores_steam_credentials(tmp_path):
    helpers = _helpers()
    home = tmp_path / "home"
    logs = home / ".steam" / "steam" / "logs"
    logs.mkdir(parents=True)
    (logs / "connection_log.txt").write_text("old-line\n" * 200 + "last-line\n")
    (logs / "loginusers.vdf").write_text("credential-never-read")
    result = helpers.collect_process_diagnostics(proc_root=tmp_path / "missing", home_roots=[home])

    assert result["processes"] == []
    assert len(result["steam_logs"]) == 1
    assert result["steam_logs"][0]["tail"].endswith("last-line\n")
    assert len(result["steam_logs"][0]["tail"].splitlines()) <= 30
    assert "credential-never-read" not in json.dumps(result)
    assert {
        "path": str(home / ".steam/steam/steamapps/libraryfolders.vdf"),
        "exists": False,
    } in result["steam_state"]


def test_process_probe_retains_evidence_when_other_home_is_inaccessible(tmp_path, monkeypatch):
    home = tmp_path / "private"
    original_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path.is_relative_to(home):
            raise PermissionError("private home")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path / "proc", home_roots=[home])
    assert result["processes"] == []
    assert all(row["exists"] is None for row in result["steam_state"])
    assert all("private home" in row["error"] for row in result["steam_state"])


def test_process_probe_captures_only_bounded_library_mapping_metadata(tmp_path):
    home = tmp_path / "home"
    library = home / ".steam/steam/steamapps/libraryfolders.vdf"
    library.parent.mkdir(parents=True)
    mapping = '"440" "0"\n' + "x" * 10000
    library.write_text(mapping)
    (library.parent / "config.vdf").write_text("credential-never-read")
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path / "proc", home_roots=[home])
    row = next(row for row in result["steam_state"] if row["path"] == str(library))
    assert row["exists"] is True
    assert row["content"] == mapping[:4096]
    assert "credential-never-read" not in json.dumps(result)


def test_workshop_download_diagnostics_keep_bounded_native_job_results(tmp_path):
    home = tmp_path / 'home'
    logs = home / '.steam/steam/logs'
    logs.mkdir(parents=True)
    for filename in ('workshop_log.txt', 'content_log.txt'):
        (logs / filename).write_text('old-line\n' * 200 + 'Get details for item failed : Timeout\n')
    (logs / 'config.vdf').write_text('credential-never-read')
    evidence = _helpers().collect_process_diagnostics(proc_root=tmp_path / 'proc', home_roots=[home])
    assert {Path(row['path']).name for row in evidence['steam_logs']} == {'workshop_log.txt', 'content_log.txt'}
    for row in evidence['steam_logs']:
        assert row['tail'].endswith('Get details for item failed : Timeout\n')
        assert len(row['tail'].splitlines()) <= 30
    assert 'credential-never-read' not in json.dumps(evidence)


def test_process_probe_lists_only_local_listeners_and_bound_udp_ports(tmp_path):
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text(
        "sl local_address rem_address st\n"
        "0: 00000000:1F90 00000000:0000 0A secret-not-copied\n"
        "1: 0100007F:1234 08080808:0050 01 secret-not-copied\n"
    )
    (net / "tcp6").write_text("sl local_address rem_address st\n")
    (net / "udp").write_text("sl local_address rem_address st\n0: 0100007F:6978 00000000:0000 07\n")
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path, home_roots=[])
    assert result["sockets"]["tcp"]["listeners"] == [
        {"address": "0.0.0.0", "port": 8080, "state": "0A"},
    ]
    assert result["sockets"]["udp"]["listeners"] == [
        {"address": "127.0.0.1", "port": 27000, "state": "07"},
    ]
    assert "error" in result["sockets"]["udp6"]
    assert "secret-not-copied" not in json.dumps(result)


def test_process_probe_bounds_socket_tables_and_handles_malformed_rows(tmp_path):
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text("header\ninvalid row\n" + "0: 00000000:1F90 00000000:0000 0A\n" * 300)
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path, home_roots=[])
    assert len(result["sockets"]["tcp"]["listeners"]) == 128


def test_stopped_container_retains_exit_evidence_without_exec():
    helpers = _helpers()
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, '{"Status":"exited","Running":false,"ExitCode":137,"OOMKilled":true}', "")

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    assert len(results) == 1
    assert json.loads(results[0][1].stdout)["OOMKilled"] is True
    assert len(calls) == 1
    assert calls[0][1]["timeout"] == 10


def test_live_container_uses_bounded_readonly_probe():
    helpers = _helpers()
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        output = '{"Running":true}' if len(calls) == 1 else '{"processes":[]}'
        return subprocess.CompletedProcess(command, 0, output, "")

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    assert len(results) == 2
    assert calls[1][0][:5] == ["docker", "exec", "alphagsm-test", "python3", "-c"]
    assert all(kwargs["timeout"] == 10 for _, kwargs in calls)
    assert all(kwargs["check"] is False for _, kwargs in calls)
    compile(calls[1][0][-1], "container-probe", "exec")


def test_diagnostic_timeout_is_returned_as_evidence():
    helpers = _helpers()

    def run(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 10, output=b"partial state")

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    assert len(results) == 1
    assert results[0][1].returncode != 0
    assert "timed out" in results[0][1].stderr
    assert results[0][1].stdout == "partial state"


@pytest.mark.parametrize("error", [FileNotFoundError("docker unavailable"), PermissionError("socket denied")])
def test_unavailable_docker_is_returned_as_evidence(error):
    helpers = _helpers()

    def run(_command, **_kwargs):
        raise error

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    assert len(results) == 1
    assert results[0][1].returncode == 1
    assert str(error) in results[0][1].stderr


def test_exec_timeout_retains_container_state():
    helpers = _helpers()
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 0, '{"Running":true}', "")
        raise subprocess.TimeoutExpired(command, 10)

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    assert len(results) == 2
    assert results[0][1].returncode == 0
    assert results[1][1].returncode == 124


@pytest.mark.parametrize("times_out", [False, True])
def test_source_stack_probe_is_isolated_and_always_cleaned_up(monkeypatch, times_out):
    helpers = _helpers()
    monkeypatch.setenv("ALPHAGSM_DIAGNOSTIC_IMAGE", "ci-image:fixture")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[1] == "inspect":
            output = '{"Running":true}'
        elif command[1] == "exec":
            output = '{"processes":[{"pid":34,"comm":"srcds_linux"}]}'
        elif command[1] == "run":
            if times_out:
                raise subprocess.TimeoutExpired(command, 30)
            output = "Steam frame without arguments"
        else:
            output = ""
        return subprocess.CompletedProcess(command, 0, output, "")

    results = helpers.collect_docker_runtime_diagnostics("alphagsm-test", run_command=run)
    stack_calls = [command for command, _kwargs in calls if command[1] == "run"]
    assert len(stack_calls) == 1
    command = stack_calls[0]
    assert command[command.index("--pid") + 1] == "container:alphagsm-test"
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert command[command.index("--cap-add") + 1] == "SYS_PTRACE"
    assert "--read-only" in command
    assert "--privileged" not in command
    assert "seccomp=unconfined" not in command
    name = command[command.index("--name") + 1]
    assert name.startswith("alphagsm-diagnostic-")
    assert calls[-1][0] == ["docker", "rm", "-f", name]
    assert results[-1][1].returncode == (124 if times_out else 0)
    compile(command[-1], "stack-probe", "exec")


def test_stack_probe_disables_debugger_execution_and_argument_output(tmp_path, monkeypatch):
    helpers = _helpers()
    process = tmp_path / "34"
    process.mkdir()
    (process / "comm").write_text("srcds_linux\n")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "#0 SteamAPI_Init ()", "")

    monkeypatch.setattr(helpers.subprocess, "run", run)
    result = helpers.collect_source_stacks(proc_root=tmp_path)
    assert len(result) == 1
    command, kwargs = calls[0]
    assert "-nx" in command and "-nh" in command
    assert "set auto-load off" in command
    assert "set print frame-arguments none" in command
    assert "thread apply all bt 12" in command
    assert "detach" in command
    assert kwargs["timeout"] == 8


def test_ci_debugger_image_survives_switch_to_test_user():
    workflow = Path(".github/workflows/unittest.yaml").read_text()
    for job in ("integration-test-standard", "integration-test-heavy", "integration-flake-recheck"):
        # Find the complete job block by its next top-level job key.
        block = re.split(r"\n  [a-z][a-z-]+:", workflow.split("\n  " + job + ":", 1)[1], maxsplit=1)[0]
        assert "ALPHAGSM_DIAGNOSTIC_IMAGE: ${{ needs.build-integration-image.outputs.image }}" in block
        assert "export ALPHAGSM_DIAGNOSTIC_IMAGE=" in block


def test_container_state_excludes_error_text_health_commands_and_probe_payloads():
    """Docker State contains operator data outside the safe state allowlist."""
    state = {'Status': 'exited', 'Running': False, 'ExitCode': 139, 'OOMKilled': False,
             'Pid': 0, 'StartedAt': '2027-01-01T00:00:00Z', 'FinishedAt': '2027-01-01T00:01:00Z',
             'Error': 'credential-never-collect',
             'Health': {'Log': [{'Output': 'packet-never-collect', 'Command': 'command-never-collect'}]}}

    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(state), '')

    results = _helpers().collect_docker_runtime_diagnostics('actual-selected-container', run_command=run)
    assert results
    template = commands[0][commands[0].index('--format') + 1]
    assert '{{json .State}}' not in template, 'request only safe state fields from Docker'
    assert '.Error' not in template and '.Health' not in template
    serialized = '\n'.join(result.stdout + result.stderr for _label, result in results)
    assert 'credential-never-collect' not in serialized
    assert 'packet-never-collect' not in serialized
    assert 'command-never-collect' not in serialized
    safe_state = json.loads(results[0][1].stdout)
    assert safe_state['ExitCode'] == 139
    assert safe_state['OOMKilled'] is False
    assert set(safe_state) <= {'Status', 'Running', 'ExitCode', 'OOMKilled', 'Pid', 'StartedAt', 'FinishedAt'}


def test_process_probe_adds_allowlisted_resource_snapshot(tmp_path):
    (tmp_path / 'meminfo').write_text('MemTotal: 8192 kB\nMemAvailable: 2048 kB\nSecretField: never-collect\n')
    (tmp_path / 'loadavg').write_text('0.25 0.50 0.75 1/100 private-process-id\n')
    result = _helpers().collect_process_diagnostics(proc_root=tmp_path, home_roots=[])
    assert result.get('resources') == {
        'memory_total_kib': 8192, 'memory_available_kib': 2048,
        'load_average': [0.25, 0.5, 0.75],
    }
    assert 'never-collect' not in json.dumps(result)
    assert 'private-process-id' not in json.dumps(result)


def _ns2_process_fixture(tmp_path):
    proc = tmp_path / 'proc'
    process = proc / '31'
    process.mkdir(parents=True)
    install = tmp_path / 'install'
    (install / 'x64').mkdir(parents=True)
    (install / 'x64' / 'server_linux').write_text('native-binary-fixture')
    (process / 'comm').write_text('server_linux\n')
    (process / 'cwd').symlink_to(install, target_is_directory=True)
    (process / 'exe').symlink_to(install / 'x64' / 'server_linux')
    (process / 'cmdline').write_bytes(
        b'server_linux\0-map\0ns2_summit\0-mods\0'
        b'7b9a2\0-webpassword\0credential-never-collect\0')
    manifests = install / 'steamapps'
    manifests.mkdir()
    (manifests / 'appmanifest_4940.acf').write_text(
        '"AppState" { "appid" "4940" "buildid" "123456" "LastOwner" "credential-never-collect" }')
    return proc, process, install


def test_ns2_metadata_preserves_build_map_mod_identity_without_full_launch_config(tmp_path):
    proc, _process, install = _ns2_process_fixture(tmp_path)
    (install / 'MapCycle.json').write_text('{"password":"configuration-never-collect"}')
    result = _helpers().collect_process_diagnostics(proc_root=proc, home_roots=[])
    identity = result['processes'][0].get('game_identity', {})
    assert identity.get('module') == 'ns2server'
    assert identity['build_id'] == '123456'
    assert identity['map'] == 'ns2_summit'
    assert identity['mod_ids'] == ['7b9a2']
    # Syntax-safe identity is not proof that a map/mod loaded or caused a crash.
    assert identity['map_mod_validation'] == 'unavailable'
    assert 'credential-never-collect' not in json.dumps(result)
    assert 'configuration-never-collect' not in json.dumps(result)


def test_ns2_crash_evidence_is_presence_and_stat_metadata_never_dump_or_stack_content(tmp_path, monkeypatch):
    proc, _process, install = _ns2_process_fixture(tmp_path)
    files = [install / 'core.31', install / 'crash.dmp', install / 'server.stackdump']
    for path in files:
        path.write_text('raw-memory-and-stack-never-collect')
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path not in files, 'crash and stack files must never be opened'
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', guarded_open)
    result = _helpers().collect_process_diagnostics(proc_root=proc, home_roots=[])
    crash = result['processes'][0].get('crash_metadata')
    assert crash, 'NS2 native crash presence must survive before teardown'
    assert {row['kind'] for row in crash} == {'core', 'minidump', 'stack'}
    assert all(row['present'] is True and row['size_bytes'] > 0 and row['mtime_ns'] > 0 for row in crash)
    assert all(set(row) == {'kind', 'present', 'size_bytes', 'mtime_ns'} for row in crash)
    assert 'raw-memory-and-stack-never-collect' not in json.dumps(result)


def test_ns2_zombie_status_retains_observed_native_signal_without_inspecting_memory(tmp_path):
    proc, process, _install = _ns2_process_fixture(tmp_path)
    # /proc/PID/stat field 52 is the native wait status, available on a zombie.
    fields = ['Z'] + ['0'] * 48 + ['11']
    (process / 'stat').write_text('31 (server_linux) ' + ' '.join(fields) + '\n')
    result = _helpers().collect_process_diagnostics(proc_root=proc, home_roots=[])
    native = result['processes'][0].get('native_exit', {})
    assert native.get('status') == 'observed'
    assert native['signal'] == 11
    assert native['exit_code'] is None


def test_ns2_live_process_does_not_invent_exit_signal_or_build_identity(tmp_path):
    proc, process, install = _ns2_process_fixture(tmp_path)
    (process / 'status').write_text('State:\tS (sleeping)\n')
    (install / 'steamapps' / 'appmanifest_4940.acf').unlink()
    result = _helpers().collect_process_diagnostics(proc_root=proc, home_roots=[])
    native = result['processes'][0].get('native_exit', {})
    assert native.get('status') == 'unavailable'
    assert native['signal'] is None
    assert native['exit_code'] is None
    assert result['processes'][0]['game_identity']['build_id'] is None


def test_smoke_container_diagnostics_exclude_launch_arguments_and_full_configuration():
    source = Path('tests/smoke_tests/steamcmd_helpers.sh').read_text()
    body = source.split('capture_container_process_diagnostics() {', 1)[1].split('\n}\n', 1)[0]
    for unsafe in ('{{.Config.Entrypoint}}', '{{.Config.Cmd}}', '{{range .Config.Env}}',
                   'ps -eo pid,ppid,stat,comm,args', "sed -n '1,160p'"):
        assert unsafe not in body, f'before-cleanup diagnostics expose operator data: {unsafe}'


def test_ark_smoke_captures_safe_runtime_before_application_logs_or_doctor():
    source = Path('tests/smoke_tests/run_arksurvivalascended.sh').read_text()
    cleanup = source.split('cleanup() {', 1)[1].split('\n}\n', 1)[0]
    assert 'capture_container_process_diagnostics "$SERVER_NAME"' in cleanup
    assert cleanup.index('capture_container_process_diagnostics') < cleanup.index('capture_application_logs')
    assert cleanup.index('capture_container_process_diagnostics') < cleanup.index('capture_runtime_diagnostics')
    assert cleanup.index('capture_container_process_diagnostics') < cleanup.index('"$SERVER_NAME" stop')
