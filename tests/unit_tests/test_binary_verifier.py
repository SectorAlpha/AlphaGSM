"""Regression coverage for the artifact acceptance harness isolation."""

import os
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from scripts import verify_binary


def test_artifact_environment_removes_checkout_and_python_configuration(tmp_path):
    env = verify_binary.clean_environment(tmp_path, {
        "PATH": "/usr/bin", "HOME": "/old/home", "PYTHONPATH": "/checkout/src",
        "PYTHONHOME": "/venv", "VIRTUAL_ENV": "/venv",
        "ALPHAGSM_CONFIG_LOCATION": "/checkout/test.conf",
        "ALPHAGSM_USERCONFIG_LOCATION": "/old/user.conf",
        "ALPHAGSM_VERSION": "wrong", "_PYI_APPLICATION_HOME_DIR": "/old/bundle",
    })
    assert env["HOME"] == str(tmp_path)
    assert env["USERPROFILE"] == str(tmp_path)
    assert env["LOCALAPPDATA"] == str(tmp_path / "AppData" / "Local")
    assert env["PATH"] == "/usr/bin"
    assert not any(key.startswith(("PYTHON", "ALPHAGSM_", "_PYI_")) for key in env)
    assert "VIRTUAL_ENV" not in env


def test_binary_acceptance_uses_shared_non_ephemeral_port_selector(monkeypatch):
    calls = []
    monkeypatch.setattr(verify_binary.select_test_port, "pick_free_port_group",
                        lambda count: calls.append(count) or 15432)
    assert verify_binary.free_port() == 15432
    assert calls == [1]


def test_verifier_controller_imports_port_selector_when_launched_directly(tmp_path):
    script = Path(verify_binary.__file__).resolve()
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONHOME")}
    result = subprocess.run([verify_binary.sys.executable, str(script), "--help"], cwd=tmp_path,
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "--minecraft-jar" in result.stdout


def test_verifier_executes_copied_artifact_directly(tmp_path, monkeypatch):
    original = tmp_path / "release" / "alphagsm"
    original.parent.mkdir()
    original.write_bytes(b"artifact bytes")
    work = tmp_path / "acceptance"
    runner = verify_binary.BinaryRunner(original, work)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "AlphaGSM 1.0", "")

    monkeypatch.setattr(verify_binary.subprocess, "run", run)
    runner.run("--version")
    command, kwargs = calls[0]
    assert command == [str(work / "bin with spaces é" / "alphagsm"), "--version"]
    assert Path(command[0]).read_bytes() == original.read_bytes()
    assert kwargs["cwd"] == work / "unrelated working directory é"
    assert not any(key.startswith("ALPHAGSM_") for key in kwargs["env"])
    assert runner.home == work / "home with spaces é"
    assert kwargs["env"]["HOME"] == str(runner.home)


def test_artifact_failure_is_not_a_success(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    monkeypatch.setattr(verify_binary.subprocess, "run", lambda command, **kwargs:
                        subprocess.CompletedProcess(command, 1, "", "missing bundled data"))
    with pytest.raises(RuntimeError, match="missing bundled data"):
        runner.run("probe", "create", "gmodserver")


def test_command_timeout_keeps_partial_output_in_owned_evidence(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1, output=b"startup evidence", stderr=b"last error")

    monkeypatch.setattr(verify_binary.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        runner.run("binarymc", "start", timeout=1)
    transcript = (runner.evidence / "commands.log").read_text()
    assert "startup evidence" in transcript
    assert "last error" in transcript


def test_failure_snapshot_is_not_overwritten_after_stop(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    runner.last_server = "binarymc"
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '{"before_stop":true}', "")

    monkeypatch.setattr(runner, "run", run)
    runner.capture_failure()
    runner.capture_failure()
    assert len(calls) == 2
    assert json.loads((runner.evidence / "failure-doctor.json").read_text())["before_stop"]


def test_verifier_configuration_uses_normal_user_lookup(tmp_path):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    config = runner.configure("process", "subprocess")
    expected = runner.home / ("AppData/Local/alphagsm" if os.name == "nt" else ".alphagsm")
    assert config == expected / "alphagsm.conf"
    assert "backend = subprocess" in config.read_text()
    assert "ALPHAGSM_CONFIG_LOCATION" not in runner.env
    system_config = (runner.binary.parent / "alphagsm.conf").read_text()
    assert f"db_path = {expected / 'downloads/db.txt'}" in system_config
    assert f"target_path = {expected / 'downloads/files'}" in system_config


def test_failure_evidence_uses_owned_directory_and_never_scans_server_files(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    runner.configure("docker", "subprocess")
    runner.last_server = "binarymc"
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        output = '{"status":"failed","runtime":{"container_running":true}}' if "doctor" in command else "last console output"
        return subprocess.CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(verify_binary.subprocess, "run", run)
    monkeypatch.setattr(Path, "rglob", lambda *args: (_ for _ in ()).throw(AssertionError("must not scan game world")))
    runner.capture_failure()
    evidence = runner.work / "evidence"
    assert json.loads((evidence / "failure-doctor.json").read_text())["runtime"]["container_running"]
    assert "last console output" in (evidence / "failure-console.log").read_text()
    assert "last console output" in (evidence / "failure-docker.log").read_text()
    assert any(command[:4] == ["docker", "logs", "--tail", "100"] for command in calls)


def test_installation_evidence_reads_private_provenance_directory(tmp_path):
    binary = tmp_path / "alphagsm"
    binary.touch()
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    runner.configure("process", "subprocess")
    provenance = runner.userconf / "conf" / ".provenance" / "binarymc.installation.json"
    provenance.parent.mkdir(parents=True)
    provenance.write_text('{"game_version": "1.21.11"}', encoding="utf-8")

    runner.capture_installation("binarymc")

    assert json.loads((runner.evidence / "installation.json").read_text())["game_version"] == "1.21.11"


def test_lifecycle_captures_failure_before_stopping_container(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    jar = tmp_path / "server.jar"
    jar.write_bytes(b"fixture")
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    events = []

    def run(*args, **kwargs):
        events.append(args[1])
        if args[1] == "setup":
            install = runner.work / "minecraft-server"
            install.mkdir()
            for filename in ("minecraft_server.jar", "eula.txt", "server.properties"):
                (install / filename).touch()
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(runner, "capture_failure", lambda: events.append("capture"))
    monkeypatch.setattr(verify_binary, "free_port", lambda: 25565)
    monkeypatch.setattr(verify_binary, "wait_for_info", lambda *args: (_ for _ in ()).throw(RuntimeError("readiness failed")))
    with pytest.raises(RuntimeError, match="readiness failed"):
        verify_binary.verify_lifecycle(runner, jar, "java", 1, "docker", None)
    assert events.index("capture") < events.index("stop")


def test_console_proof_reads_public_logs_without_scanning_root_owned_world(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    jar = tmp_path / "server.jar"
    jar.write_bytes(b"fixture")
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[1] == "setup":
            install = runner.work / "minecraft-server"
            install.mkdir()
            for filename in ("minecraft_server.jar", "eula.txt", "server.properties"):
                (install / filename).touch()
        output = {
            "status": "Server isn't running" if any(call[1] == "stop" for call in calls) else "Server is running",
            "query": "Server port is open", "info": "Server info (SLP",
            "logs": next((call[2] for call in reversed(calls) if call[1] == "send"), ""),
        }.get(args[1], "")
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(verify_binary, "free_port", lambda: 25565)
    monkeypatch.setattr(verify_binary, "wait_for_info", lambda *args: None)
    monkeypatch.setattr(verify_binary.socket, "create_connection", lambda *args, **kwargs:
                        (_ for _ in ()).throw(ConnectionRefusedError()))
    monkeypatch.setattr(Path, "rglob", lambda *args: (_ for _ in ()).throw(PermissionError("root-owned world")))
    verify_binary.verify_lifecycle(runner, jar, "java", 1, "docker", None)
    assert ("binarymc", "logs", "-n", "100") in calls


def test_lifecycle_verifies_ordinary_restart_and_unicode_input_after_each_start(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    jar = tmp_path / "server.jar"
    jar.write_bytes(b"fixture")
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    calls = []
    sent = []
    state = {"running": False}

    def run(*args, **kwargs):
        calls.append(args)
        command = args[1]
        if command == "setup":
            install = runner.work / "minecraft-server"
            install.mkdir()
            for filename in ("minecraft_server.jar", "eula.txt", "server.properties"):
                (install / filename).touch()
        if command in ("start", "restart"):
            state["running"] = True
        if command == "stop":
            state["running"] = False
        if command == "send":
            sent.append(args[2])
        output = {
            "status": "Server is running" if state["running"] else "Server isn't running",
            "query": "Server port is open", "info": "Server info (SLP",
            "logs": sent[-1] if sent else "",
        }.get(command, "")
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(verify_binary, "free_port", lambda: 25565)
    ready = []
    monkeypatch.setattr(verify_binary, "wait_for_info", lambda *args: ready.append(args))
    monkeypatch.setattr(verify_binary.socket, "create_connection", lambda *args, **kwargs:
                        (_ for _ in ()).throw(ConnectionRefusedError()))
    result = verify_binary.verify_lifecycle(runner, jar, "java", 1, "process", None)
    assert [args[1] for args in calls].count("setup") == 1
    assert [args[1] for args in calls].count("start") == 1
    assert [args[1] for args in calls].count("restart") == 1
    assert len(ready) == 2
    assert len(sent) == 2 and sent[0] != sent[1]
    assert all("café" in text for text in sent)
    assert result == {"protocol": "slp", "unicodeConsole": True, "restartVerified": True,
                      "shutdownVerified": True}


def test_workflow_uploads_only_owned_evidence_directories():
    workflow = Path(".github/workflows/binary.yml").read_text()
    assert "binary-evidence/evidence/" in workflow
    assert "binary-docker-evidence/evidence/" in workflow
    assert "binary-docker-evidence/**/*.log" not in workflow


def test_windows_updater_probe_boots_the_copied_native_executable(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm.exe"
    binary.write_bytes(b"built executable")
    runner = verify_binary.BinaryRunner(binary, tmp_path / "acceptance")
    monkeypatch.setattr(verify_binary.subprocess, "Popen", lambda command, **kwargs:
                        SimpleNamespace(pid=12345, communicate=lambda timeout: ("", ""), returncode=0))
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        manifest = Path(command[-1])
        payload = json.loads(manifest.read_text())
        assert payload["parent_pid"] == 12345
        assert payload['version'] == '1.2.3'
        assert payload['release_target'] in {'windows-x86_64', 'windows-aarch64'}
        stage = manifest.parent
        assert (stage/'release-manifest.sigstore.json').is_file()
        assert json.loads((stage/'release-manifest.sigstore.json').read_text())['dsseEnvelope']
        (stage / "result.txt").write_text("Update failed: Release proof failed trusted identity or signature verification.")
        (stage / "replacement.exe").unlink()
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(verify_binary.subprocess, "run", run)
    report = verify_binary.verify_windows_updater(runner)
    assert report['untrustedProofRejection'] == 'passed'
    assert report['authenticatedReplacement'] == 'requires-official-release-proof'
    command, kwargs = calls[0]
    assert command[1] == "--_complete-self-update"
    assert Path(command[0]).name == "helper.exe"
    assert Path(command[0]).read_bytes() == binary.read_bytes()
    assert kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert "ALPHAGSM_CONFIG_LOCATION" not in kwargs["env"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory permission contract")
def test_acceptance_uses_read_only_unicode_binary_directory_and_restores_permissions(tmp_path, monkeypatch):
    binary = tmp_path / "alphagsm"
    binary.touch()
    work = tmp_path / "acceptance"
    monkeypatch.setattr(verify_binary.sys, "argv", ["verify_binary.py", str(binary),
                        "--resources-only", "--work-dir", str(work)])
    monkeypatch.setattr(verify_binary.BinaryRunner, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess([], 0, "AlphaGSM test", ""))
    monkeypatch.setattr(verify_binary, "verify_binary_identity", lambda *args: {"platform": "linux", "architecture": "X64"})
    observed = []

    def check_permissions(runner):
        observed.append(runner.binary.parent)
        assert " " in str(runner.binary)
        assert "é" in str(runner.binary)
        assert runner.binary.parent.stat().st_mode & 0o222 == 0

    monkeypatch.setattr(verify_binary, "verify_release_proof_runtime", lambda *_args: {"untrustedProofRejection":"passed"}, raising=False)
    monkeypatch.setattr(verify_binary, "verify_resources", check_permissions)
    monkeypatch.setattr(verify_binary, "verify_desktop_protocol", lambda *_args: None)
    monkeypatch.setattr(verify_binary, "verify_installation_folder", lambda *_args: None)
    verify_binary.main()
    assert observed[0].stat().st_mode & 0o700 == 0o700


def test_resource_acceptance_exercises_bulk_worker_commands(tmp_path):
    import json
    calls = []
    def run(*args):
        calls.append(args)
        if args[:3] == ('template', 'set', 'servername'):
            (tmp_path / 'template-server/DedicatedServerConfig.json').write_text(json.dumps({'LobbyConfig': {'Name': 'test'}}))
        return SimpleNamespace(stdout='resource0\nresource1\n')
    runner = SimpleNamespace(work=tmp_path, run=run)
    verify_binary.verify_resources(runner)
    assert ('nativeworkshop', 'create', 'asrdserver') in calls
    assert ('2', 'resource0', 'resource1', 'list') in calls
    assert ('2', 'resource0', 'resource1', 'status') in calls


def test_desktop_protocol_acceptance_exercises_all_operations(desktop_cli_responses):
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return desktop_cli_responses(*args, **kwargs)
    verify_binary.verify_desktop_protocol(SimpleNamespace(run=run), "AlphaGSM test")
    assert ("desktop", "mod-state", "nativeworkshop", "read") in calls
    assert {args[1] for args in calls} == {"capabilities", "catalog", "connection", "first-start", "game-requirements",
                                         "mod-state", "module-commands", "settings"}


@pytest.mark.parametrize("failure", [None, "missing-state", "wrong-folder", "files-created", "duplicate-accepted"])
def test_folder_acceptance_checks_persisted_state_and_no_downloads(tmp_path, failure):
    work = tmp_path / "acceptance"
    work.mkdir()
    userconf = work / "profile"
    (userconf / "conf").mkdir(parents=True)
    env = {"PATH": "original-path"}
    calls = []

    def run(*args, check=True):
        assert env["PATH"] == ""
        assert args[:3] == ("desktop", "installation-folder", "create")
        calls.append(args)
        server_id, _, folder, setup = args[3:]
        assert setup == "null"
        definition = userconf / "conf" / (server_id + ".json")
        if definition.exists():
            return subprocess.CompletedProcess(args, 0 if failure == "duplicate-accepted" else 1, "", "")
        if failure != "missing-state":
            definition.write_text(json.dumps({"module": "terraria.vanilla", "dir": folder if failure != "wrong-folder" else str(work / "unexpected")}))
        if failure == "files-created":
            Path(folder).mkdir()
            (Path(folder) / "downloaded").write_text("unwanted download")
        return subprocess.CompletedProcess(args, 0, "", "")

    runner = SimpleNamespace(work=work, userconf=userconf, env=env, run=run)
    if failure:
        with pytest.raises((AssertionError, FileNotFoundError)):
            verify_binary.verify_installation_folder(runner)
    else:
        verify_binary.verify_installation_folder(runner)
        assert len(calls) == 2
    assert env["PATH"] == "original-path"


@pytest.mark.parametrize('system,arch', [('linux','X64'),('linux','ARM64'),('windows','X64'),('windows','ARM64'),('macos','X64'),('macos','ARM64')])
def test_every_native_target_executes_bundled_pinned_verifier(tmp_path, system, arch):
    assert hasattr(verify_binary, 'verify_release_proof_runtime'), 'All-target frozen verifier acceptance is missing'
    calls = []
    def run(*args, **kwargs):
        calls.append((args, kwargs))
        assert args[0] == '--_verify-release-proof'
        assert Path(args[1]).read_bytes() == b'{}'
        assert json.loads(Path(args[2]).read_text())['dsseEnvelope']
        assert args[3] == '1.2.3'
        assert args[4] == system+'-'+('x86_64' if arch=='X64' else 'aarch64')
        return subprocess.CompletedProcess(args, 1, '', 'Release proof failed trusted identity or signature verification.')
    runner = SimpleNamespace(work=tmp_path, run=run)
    report = verify_binary.verify_release_proof_runtime(runner, {'platform':system,'architecture':arch})
    assert report['untrustedProofRejection'] == 'passed'
    assert report['authenticatedReplacement'] == 'requires-official-release-proof'
    assert calls[0][1]['check'] is False


@pytest.mark.parametrize('message,code', [('Maintained release verifier is unavailable',1),('TUF root download failed',1),('',0)])
def test_frozen_verifier_acceptance_never_counts_missing_library_or_unexpected_success(tmp_path, message, code):
    assert hasattr(verify_binary, 'verify_release_proof_runtime'), 'All-target frozen verifier acceptance is missing'
    runner = SimpleNamespace(work=tmp_path, run=lambda *args, **kwargs: subprocess.CompletedProcess(args,code,'',message))
    with pytest.raises(RuntimeError):
        verify_binary.verify_release_proof_runtime(runner, {'platform':'linux','architecture':'X64'})
