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


@pytest.mark.parametrize("process_name", ["srcds_linux", "ExfilServer-Lin"])
@pytest.mark.parametrize("times_out", [False, True])
def test_native_stack_probe_is_isolated_and_always_cleaned_up(monkeypatch, times_out, process_name):
    helpers = _helpers()
    monkeypatch.setenv("ALPHAGSM_DIAGNOSTIC_IMAGE", "ci-image:fixture")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[1] == "inspect":
            output = '{"Running":true}'
        elif command[1] == "exec":
            output = json.dumps({"processes": [{"pid": 34, "comm": process_name}]})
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
    capabilities = [command[index + 1] for index, value in enumerate(command) if value == "--cap-add"]
    assert capabilities == ["SYS_PTRACE", "DAC_OVERRIDE"]
    assert "--read-only" in command
    assert "--privileged" not in command
    assert "seccomp=unconfined" not in command
    name = command[command.index("--name") + 1]
    assert name.startswith("alphagsm-diagnostic-")
    assert calls[-1][0] == ["docker", "rm", "-f", name]
    assert results[-1][1].returncode == (124 if times_out else 0)
    compile(command[-1], "stack-probe", "exec")


@pytest.mark.parametrize("process_name", ["srcds_linux", "ExfilServer-Lin"])
def test_stack_probe_disables_debugger_execution_and_argument_output(tmp_path, monkeypatch, process_name):
    helpers = _helpers()
    process = tmp_path / "34"
    process.mkdir()
    (process / "comm").write_text(process_name + "\n")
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
    assert "set print entry-values no" in command
    assert "thread apply all bt 12" in command
    assert "detach" in command
    assert kwargs["timeout"] == 8


def test_process_probe_reads_only_port_logs_matching_observed_game_ports(tmp_path):
    process = tmp_path / "proc/17"
    process.mkdir(parents=True)
    (process / "cmdline").write_bytes(b"ExfilServer\0-Port=17770\0-QueryPort=27015\0")
    logs = tmp_path / "home/.steam/steam/logs"
    logs.mkdir(parents=True)
    (logs / "connection_log_17770.txt").write_text("old-line\n" * 200 + "native-game-logged-on\n")
    for name in ("connection_log_27015.txt", "connection_log_secret.txt", "connection_log_65536.txt"):
        (logs / name).write_text("credential-never-read")

    result = _helpers().collect_process_diagnostics(
        proc_root=tmp_path / "proc", home_roots=[tmp_path / "home"],
    )

    assert [Path(row["path"]).name for row in result["steam_logs"]] == ["connection_log_17770.txt"]
    assert result["steam_logs"][0]["tail"].endswith("native-game-logged-on\n")
    assert len(result["steam_logs"][0]["tail"].splitlines()) <= 30
    assert "credential-never-read" not in json.dumps(result)


def test_process_probe_port_logs_share_existing_eight_log_budget(tmp_path):
    process = tmp_path / "proc/17"
    process.mkdir(parents=True)
    (process / "cmdline").write_bytes(b"ExfilServer\0-Port=17770\0-Port=17771\0-Port=17772\0")
    logs = tmp_path / "home/.steam/steam/logs"
    logs.mkdir(parents=True)
    for name in ("workshop_log.txt", "content_log.txt", "connection_log.txt", "console_log.txt",
                 "stderr.txt", "appinfo_log.txt", "connection_log_17770.txt",
                 "connection_log_17771.txt", "connection_log_17772.txt"):
        (logs / name).write_text("bounded-native-evidence\n")

    result = _helpers().collect_process_diagnostics(
        proc_root=tmp_path / "proc", home_roots=[tmp_path / "home"],
    )

    assert len(result["steam_logs"]) == 8
    assert {Path(row["path"]).name for row in result["steam_logs"]} >= {
        "connection_log_17770.txt", "connection_log_17771.txt",
    }
    assert "connection_log_17772.txt" not in {Path(row["path"]).name for row in result["steam_logs"]}


def test_ci_debugger_image_survives_switch_to_test_user():
    workflow = Path(".github/workflows/unittest.yaml").read_text()
    for job in ("integration-test-standard", "integration-test-heavy", "integration-flake-recheck"):
        # Find the complete job block by its next top-level job key.
        block = re.split(r"\n  [a-z][a-z-]+:", workflow.split("\n  " + job + ":", 1)[1], maxsplit=1)[0]
        assert "ALPHAGSM_DIAGNOSTIC_IMAGE: ${{ needs.build-integration-image.outputs.image }}" in block
        assert "export ALPHAGSM_DIAGNOSTIC_IMAGE=" in block


def test_exfil_native_log_is_bounded_and_other_files_are_not_read(tmp_path):
    process = tmp_path / "proc/17"
    process.mkdir(parents=True)
    (process / "comm").write_text("ExfilServer-Lin\n")
    logs = tmp_path / "server/Exfil/Saved/Logs"
    logs.mkdir(parents=True)
    (logs / "Exfil.log").write_text("old-line\n" * 2000 + "native-listener-ready\n")
    (logs / "credentials.txt").write_text("credential-never-read")
    result = _helpers().collect_process_diagnostics(
        proc_root=tmp_path / "proc", home_roots=[], server_root=tmp_path / "server",
    )
    assert len(result["native_engine_logs"]) == 1
    tail = result["native_engine_logs"][0]["tail"]
    assert tail.endswith("native-listener-ready\n")
    assert len(tail.encode()) <= 8192
    assert len(tail.splitlines()) <= 80
    assert "credential-never-read" not in json.dumps(result)


def test_exfil_native_log_does_not_follow_out_of_tree_symlink(tmp_path):
    process = tmp_path / "proc/17"
    process.mkdir(parents=True)
    (process / "comm").write_text("ExfilServer-Lin\n")
    logs = tmp_path / "server/Exfil/Saved/Logs"
    logs.mkdir(parents=True)
    private = tmp_path / "private"
    private.write_text("credential-never-read")
    (logs / "Exfil.log").symlink_to(private)
    result = _helpers().collect_process_diagnostics(
        proc_root=tmp_path / "proc", home_roots=[], server_root=tmp_path / "server",
    )
    assert result["native_engine_logs"] == []
    assert "credential-never-read" not in json.dumps(result)
