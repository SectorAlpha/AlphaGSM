"""Observe the unchanged ARK lifecycle; never replace its results/assertions."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def _write(name, payload):
    directory = Path(os.environ["ALPHAGSM_RCON_TRACE_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / name).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


def _safe_record(name, payload):
    try:
        _write(name, payload)
    except OSError:
        pass


def _snapshot(server_name, stage):
    report = {"event": "resource_snapshot", "stage": stage,
              "monotonic": time.monotonic(), "wall_time": time.time(),
              "expected_container_name": "alphagsm-" + server_name, "containers": []}
    try:
        report["resources"] = {}
        for name in ("/proc/loadavg", "/proc/meminfo", "/proc/pressure/cpu", "/proc/pressure/io",
                     "/proc/pressure/memory", "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max",
                     "/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/cpu.stat"):
            path = Path(name)
            if path.exists():
                report["resources"][name] = path.read_text()[:16384]
        listing = subprocess.run(["docker", "ps", "-a", "--format", "{{.ID}} {{.Names}}"],
                                 capture_output=True, text=True, timeout=10, check=False)
        report["docker_list_returncode"] = listing.returncode
        for line in listing.stdout.splitlines():
            identifier, _, container_name = line.partition(" ")
            if container_name != report["expected_container_name"]:
                continue
            # Docker is instructed to return only this explicit metadata schema.
            template = '{"state":{"Status":{{json .State.Status}},"Running":{{json .State.Running}},"OOMKilled":{{json .State.OOMKilled}},"ExitCode":{{json .State.ExitCode}},"Pid":{{json .State.Pid}},"StartedAt":{{json .State.StartedAt}},"FinishedAt":{{json .State.FinishedAt}}},"image_id":{{json .Image}},"ports":{{json .NetworkSettings.Ports}}}'
            inspected = subprocess.run(["docker", "inspect", "--format", template, identifier],
                                       capture_output=True, text=True, timeout=10, check=False)
            value = json.loads(inspected.stdout)
            value.update(container_id=identifier, container_name=container_name)
            state = value.get("state", {})
            value["state"] = {key: state.get(key) for key in
                              ("Status", "Running", "OOMKilled", "ExitCode", "Pid", "StartedAt", "FinishedAt")}
            digests = subprocess.run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", value["image_id"]],
                                     capture_output=True, text=True, timeout=10, check=False)
            value["repo_digests"] = json.loads(digests.stdout)
            stats = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{json .}}", identifier],
                                   capture_output=True, text=True, timeout=10, check=False)
            value["stats_returncode"] = stats.returncode
            value["stats"] = [json.loads(row) for row in stats.stdout.splitlines()]
            report["containers"].append(value)
    except Exception as exc:
        report["diagnostic_error_type"] = type(exc).__name__
    _safe_record("resources.jsonl", report)


def pytest_collection_modifyitems(items):
    helpers = [module for module in list(sys.modules.values())
               if str(getattr(module, "__file__", "")).endswith("/tests/integration_tests/conftest.py")]
    if len(helpers) != 1:
        raise RuntimeError("Expected exactly one integration helper module")
    helper = helpers[0]
    original = helper.run_alphagsm
    original_doctor = helper._capture_doctor_json
    tools_dir = str(Path(__file__).resolve().parent)
    source = str(Path(helper.REPO_ROOT, "src/utils/query.py").resolve())
    command_counter = 0

    def observe_doctor(env, server_name, stage):
        if stage == "query":
            _snapshot(server_name, "query-failure-before-original-doctor")
        return original_doctor(env, server_name, stage)

    def observe_command(env, *args, **kwargs):
        nonlocal command_counter
        command_counter += 1
        command_id = command_counter
        verb = args[1] if len(args) >= 2 else "unknown"
        # Do not record arbitrary command arguments, output, env or exceptions.
        verb = verb if verb in {"create", "set", "setup", "dump", "start", "status", "query", "info", "doctor", "logs", "stop"} else "other"
        if verb == "stop":
            _snapshot(args[0], "before-stop")
        traced_env = env.copy()
        traced_env["PYTHONPATH"] = tools_dir + os.pathsep + env.get("PYTHONPATH", "")
        traced_env["ALPHAGSM_DIAGNOSTIC_QUERY_PATH"] = source
        traced_env["ALPHAGSM_TRACE_COMMAND_ID"] = str(command_id)
        start = time.monotonic()
        _safe_record("commands.jsonl", {"event": "command_start", "verb": verb, "command_id": command_id, "monotonic": start,
                                         "wall_time": time.time(), "json_requested": "--json" in args})
        try:
            result = original(traced_env, *args, **kwargs)
        except BaseException:
            _safe_record("commands.jsonl", {"event": "command_exception", "verb": verb, "command_id": command_id,
                                             "monotonic": time.monotonic(), "duration": time.monotonic() - start})
            raise
        _safe_record("commands.jsonl", {"event": "command_finish", "verb": verb, "command_id": command_id,
                                         "monotonic": time.monotonic(), "duration": time.monotonic() - start,
                                         "returncode": result.returncode})
        return result

    helper._capture_doctor_json = observe_doctor
    helper.run_alphagsm = observe_command
    for item in items:
        module = item.module
        if getattr(module, "run_alphagsm", None) is original:
            module.run_alphagsm = observe_command
    _safe_record("commands.jsonl", {"event": "instrumentation_ready", "source": source,
                                     "central_helper_patched": helper.run_alphagsm is observe_command,
                                     "stop_alias_patched": all(getattr(item.module, "run_alphagsm", None) is observe_command for item in items)})
