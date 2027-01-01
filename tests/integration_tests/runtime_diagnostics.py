"""Read-only, bounded Docker evidence for failed integration readiness.

Returned output can contain game log text; callers must apply their normal
diagnostic redaction before printing or persisting it.
"""

import inspect
import json
import os
import re
from pathlib import Path
import subprocess
import uuid


def collect_process_diagnostics(proc_root="/proc", home_roots=None):
    """Read wait states, numeric port flags and Steam logs; omit other argv and env."""

    import ipaddress
    import re
    import stat
    import sys
    from itertools import islice

    def read_text(path, limit=4096):
        try:
            with path.open("rb") as handle:
                return handle.read(limit).decode("utf-8", errors="replace").strip()
        except OSError as exc:
            return f"unavailable: {exc}"

    def native_metadata(process, row, args):
        # Identify the installed NS2 executable, not an arbitrary process name.
        if row["comm"] != "server_linux":
            return
        try:
            root = (process / "cwd").resolve(strict=True)
            executable = (process / "exe").resolve(strict=True)
            if executable != root / "x64" / "server_linux":
                return
        except OSError:
            return
        identity = {"module": "ns2server", "build_id": None, "map": None,
                    "mod_ids": [], "map_mod_validation": "unavailable"}
        manifest = read_text(root / "steamapps" / "appmanifest_4940.acf", 16384)
        app = re.search(r'"appid"\s*"([0-9]{1,10})"', manifest)
        build = re.search(r'"buildid"\s*"([0-9]{1,20})"', manifest)
        if app and app[1] == "4940" and build:
            identity["build_id"] = build[1]
        for index, arg in enumerate(args[:128]):
            value = args[index + 1] if index + 1 < len(args) else ""
            if arg == "-map" and re.fullmatch(r"ns2_[a-zA-Z0-9_-]{1,120}", value):
                identity["map"] = value
            if arg == "-mods":
                identifiers = value.split()
                if len(identifiers) <= 32 and all(re.fullmatch(r"[a-fA-F0-9]{1,16}", item)
                                                   for item in identifiers):
                    identity["mod_ids"] = identifiers
        row["game_identity"] = identity
        native = {"status": "unavailable", "signal": None, "exit_code": None}
        fields = read_text(process / "stat").rpartition(")")[2].split()
        if len(fields) >= 50 and fields[0] == "Z" and fields[49].isascii() and fields[49].isdigit():
            wait_status = int(fields[49])
            if 0 <= wait_status <= 65535:
                signum = wait_status & 127
                if signum != 127:
                    native.update(status="observed", signal=signum or None,
                                  exit_code=None if signum else (wait_status >> 8) & 255)
        row["native_exit"] = native
        row["crash_metadata"] = []
        try:
            for entry in islice(root.iterdir(), 256):
                kind = ("core" if entry.name == "core" or entry.name.startswith("core.") else
                        "minidump" if entry.name.endswith(".dmp") else
                        "stack" if entry.name.endswith(".stackdump") else None)
                if kind is None:
                    continue
                metadata = entry.lstat()
                if stat.S_ISREG(metadata.st_mode):
                    row["crash_metadata"].append({"kind": kind, "present": True,
                                                  "size_bytes": metadata.st_size,
                                                  "mtime_ns": metadata.st_mtime_ns})
                if len(row["crash_metadata"]) >= 16:
                    break
        except OSError:
            pass

    resources = {"memory_total_kib": None, "memory_available_kib": None, "load_average": None}
    for line in read_text(Path(proc_root) / "meminfo").splitlines():
        match = re.fullmatch(r"(MemTotal|MemAvailable):\s+([0-9]{1,16}) kB", line)
        if match:
            resources[{"MemTotal": "memory_total_kib", "MemAvailable": "memory_available_kib"}[match[1]]] = int(match[2])
    load = read_text(Path(proc_root) / "loadavg").split()[:3]
    if len(load) == 3 and all(re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8})?", value) for value in load):
        resources["load_average"] = list(map(float, load))

    process_rows = []
    for process in sorted(Path(proc_root).glob("[0-9]*"))[:32]:
        row = {"pid": int(process.name), "comm": read_text(process / "comm")}
        args = read_text(process / "cmdline").split("\0")
        row["port_arguments"] = []
        for index, argument in enumerate(args[:128]):
            option, separator, value = argument.lower().partition("=")
            if option not in ("-port", "-queryport", "-statusport", "-serverport",
                              "+port", "+server.port", "+server.queryport"):
                continue
            if not separator:
                value = args[index + 1] if index + 1 < len(args) else ""
            if value.isascii() and value.isdigit() and len(value) <= 5 and int(value) <= 65535:
                row["port_arguments"].append({"option": option, "port": int(value)})
        row["status"] = [
            line for line in read_text(process / "status").splitlines()
            if line.startswith(("State:", "Uid:", "Threads:", "Seccomp:", "NoNewPrivs:", "CapEff:"))
        ]
        row["wchan"] = read_text(process / "wchan")
        try:
            row["stdin"] = os.readlink(process / "fd" / "0")
        except OSError as exc:
            row["stdin"] = f"unavailable: {exc}"
        row["threads"] = [
            {"tid": int(thread.name), "wchan": read_text(thread / "wchan")}
            for thread in sorted((process / "task").glob("[0-9]*"))[:16]
        ]
        row["steam_libraries"] = sorted({
            line.split()[-1] for line in read_text(process / "maps", 65536).splitlines()
            if "/" in line and any(name in line for name in (
                "steamclient.so", "libsteam_api.so", "libtier0_s.so", "libvstdlib_s.so"))
        })
        native_metadata(process, row, args)
        process_rows.append(row)

    if home_roots is None:
        home_roots = [os.environ.get("HOME", "/root"), "/root", "/home/alphagsm", "/home/steam"]
    home_roots = list(dict.fromkeys(str(home) for home in home_roots))[:4]
    steam_state = []
    for home in home_roots:
        for relative in (
            ".steam/sdk32/steamclient.so", ".steam/sdk64/steamclient.so",
            ".steam/steam/steamapps/libraryfolders.vdf",
            ".local/share/Steam/steamapps/libraryfolders.vdf",
        ):
            path = Path(home) / relative
            row = {"path": str(path)}
            try:
                row["exists"] = path.exists()
                if row["exists"] and relative.endswith("/libraryfolders.vdf"):
                    row["content"] = read_text(path)
            except OSError as exc:
                row.update(exists=None, error=str(exc))
            steam_state.append(row)
    log_rows = []
    seen = set()
    for home in home_roots:
        for relative in (".steam/steam/logs", ".steam/steamcmd/logs", "Steam/logs", ".local/share/Steam/logs"):
            for filename in ("workshop_log.txt", "content_log.txt", "connection_log.txt",
                             "console_log.txt", "stderr.txt", "appinfo_log.txt"):
                path = Path(home) / relative / filename
                if len(log_rows) >= 8 or str(path) in seen:
                    continue
                seen.add(str(path))
                try:
                    if not path.is_file():
                        continue
                    with path.open("rb") as handle:
                        handle.seek(0, os.SEEK_END)
                        handle.seek(max(0, handle.tell() - 8192))
                        tail = handle.read(8192).decode("utf-8", errors="replace")
                    tail = "".join(tail.splitlines(keepends=True)[-30:])
                except OSError as exc:
                    tail = f"unavailable: {exc}"
                log_rows.append({"path": str(path), "tail": tail})
    sockets = {}
    remaining = 128
    for protocol in ("tcp", "tcp6", "udp", "udp6"):
        table = {"listeners": []}
        sockets[protocol] = table
        try:
            with (Path(proc_root) / "net" / protocol).open(encoding="ascii") as handle:
                # Limit input as well as output; only local addresses are retained.
                lines = handle.read(65536).splitlines()[1:513]
            for line in lines:
                fields = line.split()
                if remaining == 0:
                    break
                if len(fields) < 4 or (protocol.startswith("tcp") and fields[3] != "0A"):
                    continue
                try:
                    address, port = fields[1].split(":")
                    port = int(port, 16)
                    packed = b"".join(int(address[index:index + 8], 16).to_bytes(4, sys.byteorder)
                                      for index in range(0, len(address), 8))
                    address = str(ipaddress.ip_address(packed))
                except (ValueError, OverflowError):
                    continue
                if port:
                    table["listeners"].append({"address": address, "port": port, "state": fields[3]})
                    remaining -= 1
        except OSError as exc:
            table["error"] = str(exc)
    return {"processes": process_rows, "steam_logs": log_rows, "steam_state": steam_state,
            "sockets": sockets, "resources": resources}


def collect_source_stacks(proc_root="/proc"):
    """Briefly attach to stalled Source engines; omit arguments and locals."""

    results = []
    for process in sorted(Path(proc_root).glob("[0-9]*"))[:32]:
        try:
            name = (process / "comm").read_text().strip()
        except OSError:
            continue
        if name not in ("srcds_linux", "srcds_linux64", "hlds_linux"):
            continue
        command = [
            "gdb", "-q", "-nx", "-nh", "-batch",
            "-iex", "set auto-load off", "-iex", "set debuginfod enabled off",
            "-iex", "set print frame-arguments none", "-iex", "set print entry-values no",
            "-ex", "set sysroot " + str(process / "root"),
            "-ex", "attach " + process.name,
            "-ex", "thread apply all bt 12", "-ex", "detach",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=8)
            output = (result.stdout + result.stderr)[-24000:]
            returncode = result.returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            output, returncode = "Stack capture unavailable: " + type(exc).__name__, 1
        results.append({"pid": int(process.name), "comm": name, "returncode": returncode, "stack": output})
        if len(results) == 2:
            break
    return results


def collect_docker_runtime_diagnostics(container_name, *, run_command=None, metadata_only=False):
    """Return bounded command results, including unavailable/exited containers."""

    if run_command is None:
        run_command = subprocess.run

    def run(command, timeout=10):
        try:
            return run_command(command, capture_output=True, text=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            return subprocess.CompletedProcess(command, 124, output, f"Diagnostic timed out after {timeout}s")
        except OSError as exc:
            return subprocess.CompletedProcess(command, 1, "", f"Diagnostic unavailable: {exc}")

    if not isinstance(container_name, str) or not container_name or container_name.startswith("-"):
        return []
    # Avoid State.Error and Health.Log, which can contain operator commands/data.
    fields = ("Status", "Running", "ExitCode", "OOMKilled", "Pid", "StartedAt", "FinishedAt")
    template = "{" + ",".join('"' + key + '":{{json .State.' + key + '}}' for key in fields) + "}"
    state = run(["docker", "inspect", "--format", template, container_name])
    if state.returncode == 0:
        try:
            payload = json.loads(state.stdout)
            safe = {}
            for key in fields:
                value = payload.get(key)
                if key in ("Running", "OOMKilled") and isinstance(value, bool):
                    safe[key] = value
                elif key in ("ExitCode", "Pid") and type(value) is int and 0 <= value <= 2**31:
                    safe[key] = value
                elif key == "Status" and value in ("created", "running", "paused", "restarting", "removing", "exited", "dead"):
                    safe[key] = value
                elif key in ("StartedAt", "FinishedAt") and isinstance(value, str) and re.fullmatch(r"[0-9TZ:.+-]{1,40}", value):
                    safe[key] = value
            state = subprocess.CompletedProcess(state.args, 0, json.dumps(safe), "")
        except (ValueError, AttributeError):
            state = subprocess.CompletedProcess(state.args, 1, "", "Container state unavailable")

    results = [("Docker container state", state)]
    if state.returncode != 0:
        return results
    try:
        running = json.loads(state.stdout).get("Running") is True
    except (ValueError, AttributeError):
        running = False
    if running:
        script = (
            "import json, os\nfrom pathlib import Path\n"
            + inspect.getsource(collect_process_diagnostics)
            + ("\nprint(json.dumps(collect_process_diagnostics(home_roots=[])))\n" if metadata_only else
               "\nprint(json.dumps(collect_process_diagnostics()))\n")
        )
        results.append(("Docker process wait states and Steam logs", run([
            "docker", "exec", container_name, "python3", "-c", script,
        ])))
        image = os.environ.get("ALPHAGSM_DIAGNOSTIC_IMAGE")
        try:
            processes = json.loads(results[-1][1].stdout).get("processes", [])
        except (ValueError, AttributeError):
            processes = []
        if not metadata_only and image and any(isinstance(row, dict) and row.get("comm") in (
            "srcds_linux", "srcds_linux64", "hlds_linux"
        ) for row in processes):
            results.append(("Docker daemon version", run([
                "docker", "version", "--format", "{{json .Server}}",
            ])))
            script = (
                "import json, subprocess\nfrom pathlib import Path\n"
                + inspect.getsource(collect_source_stacks)
                + "\nprint(json.dumps(collect_source_stacks()))\n"
            )
            # Only the short-lived debugger gets ptrace permission. The game
            # retains its original capabilities, seccomp profile and network.
            probe_name = "alphagsm-diagnostic-" + uuid.uuid4().hex
            try:
                results.append(("Source native stack traces", run([
                    "docker", "run", "--rm", "--pull", "never", "--name", probe_name,
                    "--pid", "container:" + container_name, "--network", "none",
                    "--cap-drop", "ALL", "--cap-add", "SYS_PTRACE",
                    "--security-opt", "no-new-privileges", "--read-only",
                    "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
                    "--entrypoint", "python3", image, "-c", script,
                ], timeout=30)))
            finally:
                # Killing a timed-out Docker CLI does not stop its container.
                run(["docker", "rm", "-f", probe_name])
    return results


def _bounded_json(path, limit=32768):
    """Read one bounded metadata file; never retain parse errors or file content."""
    with Path(path).open('rb') as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Metadata exceeds limit')
    return json.loads(data)


def _case_key(env):
    import hashlib

    case = env.get('ALPHAGSM_CI_SCRIPT') or env.get('PYTEST_CURRENT_TEST', '').rsplit(' (', 1)[0]
    return hashlib.sha256(case.encode()).hexdigest() if case else None


def _source_identity(env):
    import hashlib

    root = Path(__file__).resolve().parents[2]
    hashes = {}
    for relative in ('alphagsm', 'src/utils/query.py', 'tests/integration_tests/conftest.py'):
        try:
            with (root / relative).open('rb') as handle:
                data = handle.read(1024 * 1024 + 1)
            hashes[relative] = hashlib.sha256(data).hexdigest() if len(data) <= 1024 * 1024 else None
        except OSError:
            hashes[relative] = None
    checkout = env.get('GITHUB_SHA', '')
    runner = {}
    for field, variable in (('run_id', 'GITHUB_RUN_ID'), ('run_attempt', 'GITHUB_RUN_ATTEMPT')):
        value = env.get(variable, '')
        runner[field] = value if re.fullmatch(r'[0-9]{1,20}', value) else None
    job = env.get('GITHUB_JOB', '')
    runner['job'] = job if re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', job) else None
    return {'source_sha256': hashes, 'checkout_sha': checkout if re.fullmatch(r'[a-f0-9]{40}', checkout) else None,
            'runner': runner}


def _selected_runtime(env):
    """Use the selected launch identity, never a synthesized container name."""
    result = {'status': 'unavailable', 'container_name': None, 'game_image_id': None,
              'native_exit_signal': None}
    directory, key = env.get('ALPHAGSM_DIAGNOSTICS_DIR'), _case_key(env)
    if not directory or not key:
        return result
    try:
        launch = _bounded_json(Path(directory) / ('launch-runtime-' + key + '.json'))
        backend = launch.get('effective_backend')
        family = launch.get('family')
        if family in ('java', 'quake-linux', 'service-console', 'simple-tcp', 'steamcmd-linux', 'wine-proton'):
            result['family'] = family
        if backend == 'process' and launch.get('process_adapter') in ('screen', 'tmux', 'subprocess'):
            result.update(status='observed', effective_backend='process', process_adapter=launch['process_adapter'])
        if backend != 'docker':
            return result
        container, image = launch.get('container_name'), launch.get('game_image_id')
        if not isinstance(container, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', container):
            return result
        if not isinstance(image, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
            return result
        result.update(status='observed', effective_backend='docker', container_name=container, game_image_id=image)
        # Metadata mode never starts the optional debugger or captures Steam logs.
        probes = collect_docker_runtime_diagnostics(container, metadata_only=True)
        for _label, probe in probes:
            if probe.returncode != 0:
                continue
            try:
                data = json.loads(probe.stdout)
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get('Running'), bool):
                result['state'] = data
            elif isinstance(data, dict) and isinstance(data.get('processes'), list):
                result['resources'] = data.get('resources')
                result['native_processes'] = [
                    {field: row[field] for field in ('pid', 'comm', 'game_identity', 'native_exit', 'crash_metadata')
                     if field in row} for row in data['processes'][:32] if isinstance(row, dict) and 'game_identity' in row
                ]
    except (OSError, ValueError, TypeError, AttributeError):
        return result
    return result


def _protocol_identity(env, command_id, provenance):
    from itertools import chain, islice

    result = {'status': 'unavailable', 'execution_ids': [], 'server_silence': None}
    directory = env.get('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR')
    if not directory:
        return result
    try:
        current = Path(directory).glob(command_id + '-*.protocol.jsonl')
        fallback = Path(directory).glob('*.protocol.jsonl')
        for path in islice(chain(current, fallback), 64):
            with path.open('rb') as handle:
                content = handle.read(16385)
            if len(content) > 16384:
                continue
            for line in content.splitlines()[:16]:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict) or event.get('schema_version') != 1:
                    continue
                if event.get('command_id') != command_id or event.get('protocol') != 'source_rcon':
                    continue
                if event.get('source_sha256') != provenance['source_sha256'].get('src/utils/query.py'):
                    continue
                if event.get('checkout_sha') != provenance['checkout_sha']:
                    continue
                execution = event.get('execution_id')
                if isinstance(execution, str) and re.fullmatch(r'[a-f0-9]{32}', execution):
                    if execution not in result['execution_ids']:
                        result['execution_ids'].append(execution)
        if result['execution_ids']:
            result['status'] = 'observed'
    except OSError:
        pass
    return result


def capture_failure_evidence(env, operation, phase, category, *, command_id=None,
                             elapsed=0.0, remaining=0.0, readiness_timeline=()):
    """Persist only fixed, bounded metadata before diagnostics can change state."""
    import math

    directory = env.get('ALPHAGSM_DIAGNOSTICS_DIR')
    if not directory:
        return None
    try:
        command_id = command_id if isinstance(command_id, str) and re.fullmatch(r'[a-f0-9]{32}', command_id) else uuid.uuid4().hex
        allowed = {'create', 'setup', 'start', 'stop', 'restart', 'status', 'query', 'info', 'send',
                   'update', 'backup', 'restore', 'mod', 'readiness'}
        provenance = _source_identity(env)
        timeline = []
        for item in readiness_timeline[-64:]:
            if not isinstance(item, dict) or item.get('operation') not in ('info', 'doctor'):
                continue
            value = item.get('elapsed_seconds')
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                continue
            outcome = item.get('outcome')
            if outcome in ('succeeded', 'failed', 'stopped', 'unavailable', 'timeout'):
                timeline.append({'operation': item['operation'], 'elapsed_seconds': value, 'outcome': outcome})
        payload = {'schema_version': 1, 'command_id': command_id,
                   'operation': operation if operation in allowed else 'unknown',
                   'phase': phase if phase in ('command', 'readiness', 'before_cleanup') else 'unknown',
                   'exception_category': category if category in ('exit_status', 'timeout', 'os_error', 'assertion', 'unknown') else 'unknown',
                   'elapsed_seconds': max(0.0, elapsed) if math.isfinite(elapsed) else 0.0,
                   'remaining_seconds': max(0.0, remaining) if math.isfinite(remaining) else 0.0,
                   'provenance': provenance, 'runtime': _selected_runtime(env),
                   'resources': collect_process_diagnostics(home_roots=[])['resources'],
                   'protocol_evidence': _protocol_identity(env, command_id, provenance),
                   'readiness_timeline': timeline}
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        target = path / (command_id + '-' + uuid.uuid4().hex + '.failure.jsonl')
        with target.open('x', encoding='utf-8') as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write('\n')
        return payload
    except Exception:  # Diagnostic failure must never replace the command failure.
        return None


if __name__ == '__main__':
    # Smoke cleanup uses the same allowlists without importing the application.
    import sys

    if sys.argv[1:] == ['--failure-metadata']:
        capture_failure_evidence(os.environ, 'readiness', 'before_cleanup', 'exit_status')
