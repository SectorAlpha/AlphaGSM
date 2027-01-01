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

    def read_pid_namespace(path):
        try:
            value = os.readlink(path)
            return value if re.fullmatch(r"pid:\[[0-9]{1,20}\]", value) else None
        except OSError:
            return None

    def native_metadata(process, row, args):
        # Identify the installed NS2 executable, not an arbitrary process name.
        if row["comm"] != "server_linux":
            return
        row["pid_namespace"] = read_pid_namespace(process / "ns" / "pid")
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
        row["start_ticks"] = int(fields[19]) if len(fields) > 19 and fields[19].isascii() and fields[19].isdigit() else None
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
        row["observed_install_root"] = str(root)
        metadata = root.stat()
        row["install_device"], row["install_inode"] = metadata.st_dev, metadata.st_ino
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
            "sockets": sockets, "resources": resources,
            "pid_namespace": read_pid_namespace(Path(proc_root) / "self" / "ns" / "pid")}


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


def verified_checkout(root=None):
    """Observe checkout identity outside any timed protocol exchange."""
    root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    try:
        result = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                                capture_output=True, text=True, check=False, timeout=5)
        value = result.stdout.strip()
        return value if result.returncode == 0 and re.fullmatch(r'[a-f0-9]{40}', value) else None
    except (OSError, subprocess.SubprocessError):
        return None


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
    checkout = env.get('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA')
    if checkout is None:
        checkout = verified_checkout(root)
    run_head = env.get('GITHUB_SHA', '')
    runner = {}
    for field, variable in (('run_id', 'GITHUB_RUN_ID'), ('run_attempt', 'GITHUB_RUN_ATTEMPT')):
        value = env.get(variable, '')
        runner[field] = value if re.fullmatch(r'[0-9]{1,20}', value) else None
    job = env.get('GITHUB_JOB', '')
    runner['job'] = job if re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', job) else None
    return {'source_sha256': hashes,
            'checkout_sha': checkout if isinstance(checkout, str) and re.fullmatch(r'[a-f0-9]{40}', checkout) else None,
            'run_head_sha': run_head if re.fullmatch(r'[a-f0-9]{40}', run_head) else None, 'runner': runner}


def observe_native_install(command, install_root, *, container=None, container_root=None):
    """Keep a selected NS2 install and observed process identities, never argv."""
    if not isinstance(command, (list, tuple)) or not command or not isinstance(install_root, str):
        return None
    executable = str(command[0]).replace("\\", "/")
    if not executable.endswith('/x64/server_linux') and executable != 'x64/server_linux':
        return None
    try:
        root = Path(install_root).resolve(strict=True)
        (root / 'x64/server_linux').resolve(strict=True).relative_to(root)
        with (root / 'steamapps/appmanifest_4940.acf').open('rb') as handle:
            manifest = handle.read(16384).decode('utf-8', errors='replace')
        if not re.search(r'"appid"\s*"4940"', manifest):
            return None
        metadata = root.stat()
    except (OSError, ValueError):
        return None
    build = re.search(r'"buildid"\s*"([0-9]{1,20})"', manifest)
    game = {'module': 'ns2server', 'build_id': build[1] if build else None,
            'map': None, 'mod_ids': [], 'map_mod_validation': 'unavailable'}
    for index, argument in enumerate(command[:128]):
        value = command[index + 1] if index + 1 < len(command) else ''
        if not isinstance(value, str):
            continue
        if argument == '-map' and re.fullmatch(r'ns2_[a-zA-Z0-9_-]{1,120}', value):
            game['map'] = value
        if argument == '-mods':
            identifiers = value.split()
            if len(identifiers) <= 32 and all(re.fullmatch(r'[a-fA-F0-9]{1,16}', item) for item in identifiers):
                game['mod_ids'] = identifiers
    selection = {'install_root': str(root), 'install_device': metadata.st_dev, 'install_inode': metadata.st_ino,
                 'game_identity': game, 'processes': []}
    if container is not None:
        if (not isinstance(container_root, str) or not container_root.startswith('/')
                or len(container_root) > 4096 or '..' in container_root.split('/')):
            return selection
        selection['container_root'] = container_root.rstrip('/') or '/'
        # Exactly one existing bounded process sample in the selected sibling.
        # The manager's /proc is a different namespace and supplies no game PID.
        for _label, probe in collect_docker_runtime_diagnostics(container, metadata_only=True):
            if probe.returncode != 0:
                continue
            try:
                data = json.loads(probe.stdout)
            except ValueError:
                continue
            if not isinstance(data, dict) or not isinstance(data.get('processes'), list):
                continue
            namespace = data.get('pid_namespace')
            for row in data['processes'][:32]:
                if not isinstance(row, dict) or row.get('comm') != 'server_linux':
                    continue
                identity = row.get('game_identity')
                if not isinstance(identity, dict) or identity.get('module') != 'ns2server':
                    continue
                current_namespace = row.get('pid_namespace') or namespace
                if (row.get('observed_install_root') != selection['container_root']
                        or not isinstance(current_namespace, str)
                        or not re.fullmatch(r'pid:\[[0-9]{1,20}\]', current_namespace)
                        or type(row.get('pid')) is not int or row['pid'] <= 0
                        or type(row.get('start_ticks')) is not int or row['start_ticks'] < 0):
                    continue
                if isinstance(namespace, str) and namespace != current_namespace:
                    continue
                if selection.get('pid_namespace') not in (None, current_namespace):
                    continue
                selection['pid_namespace'] = current_namespace
                observed = {'pid': row['pid'], 'start_ticks': row['start_ticks'],
                            'pid_namespace': current_namespace, 'observed_install_root': selection['container_root']}
                for source, field in (('install_device', 'container_device'), ('install_inode', 'container_inode')):
                    if type(row.get(source)) is int and row[source] >= 0:
                        observed[field] = row[source]
                selection['processes'].append(observed)
        return selection
    for row in collect_process_diagnostics(home_roots=[])['processes']:
        if row.get('observed_install_root') != str(root) or row.get('comm') != 'server_linux':
            continue
        if type(row.get('pid')) is int and type(row.get('start_ticks')) is int:
            selection['processes'].append({'pid': row['pid'], 'start_ticks': row['start_ticks']})
    return selection


def _native_snapshot(selection, processes=None, *, pid_namespace=None):
    """Use retained launch identity plus fresh stat metadata after process death."""
    import stat
    from itertools import islice

    if not isinstance(selection, dict):
        return []
    try:
        root = Path(selection['install_root'])
        metadata = root.stat()
        if (not root.is_absolute() or not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_dev != selection.get('install_device') or metadata.st_ino != selection.get('install_inode')):
            return []
        original = selection['game_identity']
        if original.get('module') != 'ns2server':
            return []
        build, map_name, mods = original.get('build_id'), original.get('map'), original.get('mod_ids', [])
        if build is not None and (not isinstance(build, str) or not re.fullmatch(r'[0-9]{1,20}', build)):
            return []
        if map_name is not None and (not isinstance(map_name, str) or not re.fullmatch(r'ns2_[a-zA-Z0-9_-]{1,120}', map_name)):
            return []
        if not isinstance(mods, list) or len(mods) > 32 or any(not isinstance(item, str) or not re.fullmatch(r'[a-fA-F0-9]{1,16}', item) for item in mods):
            return []
        game = {'module': 'ns2server', 'build_id': build, 'map': map_name, 'mod_ids': mods,
                'map_mod_validation': 'unavailable'}
        crashes = []
        for entry in islice(root.iterdir(), 256):
            kind = ('core' if entry.name == 'core' or entry.name.startswith('core.') else
                    'minidump' if entry.name.endswith('.dmp') else 'stack' if entry.name.endswith('.stackdump') else None)
            if kind:
                info = entry.lstat()
                if stat.S_ISREG(info.st_mode):
                    crashes.append({'kind': kind, 'present': True, 'size_bytes': info.st_size, 'mtime_ns': info.st_mtime_ns})
            if len(crashes) >= 16:
                break
        rows = []
        container_root = selection.get('container_root')
        namespace = selection.get('pid_namespace')
        container_selection = isinstance(container_root, str) and isinstance(namespace, str)
        if container_root is not None and (not isinstance(container_root, str) or not container_root.startswith('/')
                                           or len(container_root) > 4096 or '..' in container_root.split('/')):
            return []
        observations = selection.get('processes', []) if container_root is None or container_selection else []
        for observed in observations[:32]:
            if not isinstance(observed, dict) or type(observed.get('pid')) is not int or type(observed.get('start_ticks')) is not int:
                continue
            row = {'pid': observed['pid'], 'comm': 'server_linux', 'game_identity': game,
                   'native_exit': {'status': 'unavailable', 'signal': None, 'exit_code': None},
                   'crash_metadata': crashes}
            if container_selection:
                if (not re.fullmatch(r'pid:\[[0-9]{1,20}\]', namespace)
                        or observed.get('pid_namespace') != namespace
                        or observed.get('observed_install_root') != container_root):
                    continue
                row.update(start_ticks=observed['start_ticks'], pid_namespace=namespace,
                           observed_install_root=container_root)
            for current in processes or ():
                if (not isinstance(current, dict) or current.get('pid') != observed['pid']
                        or current.get('start_ticks') != observed['start_ticks']
                        or current.get('comm') != 'server_linux'):
                    continue
                if container_selection:
                    current_namespace = current.get('pid_namespace') or pid_namespace
                    if (current_namespace != namespace or pid_namespace not in (None, namespace)
                            or current.get('observed_install_root') not in (None, container_root)):
                        continue
                    # Host/job mount identity above and these container numbers
                    # belong to different filesystems: compare each only in its own namespace.
                    if any(key in observed and current.get(source) not in (None, observed[key])
                           for key, source in (('container_device', 'install_device'), ('container_inode', 'install_inode'))):
                        continue
                native = current.get('native_exit', {})
                if not isinstance(native, dict) or native.get('status') != 'observed':
                    continue
                signal, exit_code = native.get('signal'), native.get('exit_code')
                if signal is not None and (type(signal) is not int or not 1 <= signal <= 127):
                    continue
                if exit_code is not None and (type(exit_code) is not int or not 0 <= exit_code <= 255):
                    continue
                if (signal is None) == (exit_code is None):
                    continue
                row['native_exit'] = {'status': 'observed', 'signal': signal, 'exit_code': exit_code}
                break
            rows.append(row)
        if not rows:
            rows.append({'pid': None, 'comm': 'server_linux', 'game_identity': game,
                         'native_exit': {'status': 'unavailable', 'signal': None, 'exit_code': None},
                         'crash_metadata': crashes})
        return rows
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return []


def _selected_runtime(env, process_snapshot):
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
            result['native_processes'] = _native_snapshot(launch.get('native_identity'), process_snapshot.get('processes', []))
        if backend != 'docker':
            return result
        container, image = launch.get('container_name'), launch.get('game_image_id')
        if not isinstance(container, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', container):
            return result
        if not isinstance(image, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
            return result
        result.update(status='observed', effective_backend='docker', container_name=container, game_image_id=image)
        result['native_processes'] = _native_snapshot(launch.get('native_identity'))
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
                result['native_processes'] = _native_snapshot(
                    launch.get('native_identity'), data['processes'], pid_namespace=data.get('pid_namespace'))
    except (OSError, ValueError, TypeError, AttributeError):
        return result
    return result


def _protocol_identity(env, command_id, provenance, operation):
    from itertools import chain, islice
    import math

    result = {'status': 'unavailable', 'execution_ids': [], 'server_silence': None}
    directory = env.get('ALPHAGSM_PROTOCOL_DIAGNOSTICS_DIR')
    source = provenance['source_sha256'].get('src/utils/query.py')
    checkout = provenance.get('checkout_sha')
    if (not directory or operation not in ('info', 'query') or not isinstance(source, str)
            or not re.fullmatch(r'[a-f0-9]{64}', source) or not isinstance(checkout, str)
            or not re.fullmatch(r'[a-f0-9]{40}', checkout)):
        return result
    stages = {'connect', 'auth_header', 'auth_body', 'auth_confirmation', 'command_send', 'response_completion'}
    categories = {'timeout', 'transport', 'protocol', 'incomplete', 'authentication', 'framing', 'request_id', 'response_limit'}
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
                if not isinstance(event, dict) or type(event.get('schema_version')) is not int or event['schema_version'] != 1:
                    continue
                if event.get('command_id') != command_id or event.get('protocol') != 'source_rcon':
                    continue
                if event.get('operation') != operation or not isinstance(event.get('stage'), str) or event['stage'] not in stages:
                    continue
                if event.get('status') not in ('completed', 'failed'):
                    continue
                if event['status'] == 'completed' and event.get('exception_category') is not None:
                    continue
                if event['status'] == 'failed' and (not isinstance(event.get('exception_category'), str) or event['exception_category'] not in categories):
                    continue
                if any(type(event.get(field)) not in (float, int) or not math.isfinite(event[field]) or event[field] < 0
                       for field in ('elapsed_seconds', 'remaining_seconds')):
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
                             elapsed=None, remaining=None, readiness_timeline=(),
                             failure_reason=None, protocol_operation=None):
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
        process_snapshot = collect_process_diagnostics(home_roots=[])
        reason = failure_reason if failure_reason in ('deadline_expired', 'runtime_stopped', 'command_failed', 'lifecycle_assertion') else 'unknown'
        payload = {'schema_version': 1, 'command_id': command_id,
                   'operation': operation if operation in allowed else 'unknown',
                   'phase': phase if phase in ('command', 'readiness', 'before_cleanup') else 'unknown',
                   'exception_category': category if category in ('exit_status', 'timeout', 'os_error', 'assertion', 'unknown') else 'unknown',
                   'failure_reason': reason,
                   'elapsed_seconds': max(0.0, elapsed) if type(elapsed) in (float, int) and math.isfinite(elapsed) else None,
                   'remaining_seconds': max(0.0, remaining) if type(remaining) in (float, int) and math.isfinite(remaining) else None,
                   'provenance': provenance, 'runtime': _selected_runtime(env, process_snapshot),
                   'resources': process_snapshot['resources'],
                   'protocol_evidence': _protocol_identity(env, command_id, provenance, protocol_operation or operation),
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


def _smoke_command_metadata(env, *, failed=False):
    """Persist or recover only a smoke command's safe correlation/timing context."""
    import math
    import time

    operation = env.get('ALPHAGSM_DIAGNOSTIC_OPERATION', 'unknown')
    allowed = {'create', 'setup', 'start', 'stop', 'restart', 'status', 'query', 'info', 'send', 'update', 'backup', 'restore', 'mod'}
    operation = operation if operation in allowed else 'unknown'
    directory, key = env.get('ALPHAGSM_DIAGNOSTICS_DIR'), _case_key(env)
    context = {}
    target = Path(directory) / ('failed-command-' + key + '.json') if directory and key else None
    if failed:
        value = env.get('ALPHAGSM_DIAGNOSTIC_STARTED', '')
        try:
            started = float(value)
            elapsed = max(0.0, time.monotonic() - started) if math.isfinite(started) else None
        except ValueError:
            elapsed = None
        context = {'command_id': env.get('ALPHAGSM_DIAGNOSTIC_COMMAND_ID'), 'operation': operation,
                   'elapsed': elapsed, 'remaining': None,
                   'checkout_sha': env.get('ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA', '')}
        if target:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Advance the active cause; every prior command remains in JSONL evidence.
            with target.open('w', encoding='utf-8') as handle:
                json.dump(context, handle)
    elif target:
        try:
            context = _bounded_json(target)
        except (OSError, ValueError):
            pass
    identifier = context.get('command_id')
    if not isinstance(identifier, str) or not re.fullmatch(r'[a-f0-9]{32}', identifier):
        identifier = None
    operation = context.get('operation') if context.get('operation') in allowed else operation
    checkout = context.get('checkout_sha')
    safe_env = dict(env)
    if isinstance(checkout, str) and re.fullmatch(r'[a-f0-9]{40}', checkout):
        safe_env['ALPHAGSM_DIAGNOSTIC_CHECKOUT_SHA'] = checkout
    known_failure = failed or identifier is not None
    return capture_failure_evidence(safe_env, operation, 'command' if failed else 'before_cleanup',
                                    'exit_status' if known_failure else 'unknown', command_id=identifier,
                                    elapsed=context.get('elapsed'), remaining=context.get('remaining'),
                                    failure_reason='command_failed' if known_failure else None)


if __name__ == '__main__':
    # Smoke helpers share these allowlists without importing the application.
    import sys
    import time

    try:
        if len(sys.argv) == 3 and sys.argv[1] == '--command-context':
            checkout = verified_checkout()
            # Source verification precedes the command's monotonic interval.
            print(uuid.uuid4().hex, checkout or '-', time.monotonic())
            if sys.argv[2] == 'create':
                key, directory = _case_key(os.environ), os.environ.get('ALPHAGSM_DIAGNOSTICS_DIR')
                if key and directory:
                    (Path(directory) / ('failed-command-' + key + '.json')).unlink(missing_ok=True)
        elif sys.argv[1:] == ['--failed-command']:
            _smoke_command_metadata(os.environ, failed=True)
        elif sys.argv[1:] == ['--failure-metadata']:
            _smoke_command_metadata(os.environ)
    except Exception:
        # A metadata sink failure cannot mask the shell command's real exit.
        pass
