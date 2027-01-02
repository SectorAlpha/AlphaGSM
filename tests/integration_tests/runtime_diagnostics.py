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
    for relative in ('alphagsm', 'src/utils/query.py', 'tests/integration_tests/conftest.py',
                     'tests/smoke_tests/ns2_workshop.py', 'tests/integration_tests/test_ns2server.py'):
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


_ASA_CASE = 'tests/integration_tests/test_arksurvivalascended.py::test_arksurvivalascended_lifecycle'
_NS2_CASE = 'tests/integration_tests/test_ns2server.py::test_ns2server_workshop_loads[docker]'
_PROBE_PHASES = {'maplist', 'origin_check', 'change_map', 'map_query', 'finalorigin'}
_PROBE_CATEGORIES = {'http', 'transport', 'decode', 'child_exit', 'timeout', 'origin', 'query', 'unknown'}


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _number(value):
    import math

    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _safe_directory(value, *, create=False):
    """Reject links in every component, including links into the same root."""
    import stat

    if not isinstance(value, (str, Path)):
        raise ValueError('Invalid metadata directory')
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or len(str(path)) > 4096:
        raise ValueError('Invalid metadata directory')
    for component in reversed((path, *path.parents)):
        try:
            info = component.lstat()
        except FileNotFoundError:
            if not create:
                raise
            component.mkdir(mode=0o700)
            info = component.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('Metadata directory is not a plain directory')
    return path


def _read_plain(path, limit):
    import stat

    path = Path(path)
    _safe_directory(path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)), 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError('Invalid metadata file')
        body = handle.read(limit + 1)
    if len(body) > limit:
        raise ValueError('Metadata exceeds limit')
    return body


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate metadata field')
        result[key] = value
    return result


def _parse_safe_json(body):
    return json.loads(body, object_pairs_hook=_unique_fields)


def _write_campaign_rows(env, suffix, rows, *, replace=False):
    """Only callers with a validated fixed schema may reach this bounded sink."""
    target = None
    try:
        content = ''.join(json.dumps(row, sort_keys=True, allow_nan=False) + '\n' for row in rows).encode()
        if len(content) > 65536 or len(rows) > 64:
            return False
        directory = _safe_directory(env.get('ALPHAGSM_DIAGNOSTICS_DIR'), create=True)
        stem = env['ALPHAGSM_CAMPAIGN_TRIAL_ID'] if replace else uuid.uuid4().hex
        destination = directory / (stem + suffix)
        if destination.is_symlink():
            return False
        target = directory / (uuid.uuid4().hex + '.tmp')
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        with os.fdopen(os.open(target, flags, 0o600), 'wb') as handle:
            handle.write(content)
        target.replace(destination)
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False
    finally:
        if target is not None:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass


def _valid_provenance(value):
    if not isinstance(value, dict) or set(value) != {'checkout_sha', 'run_head_sha', 'source_sha256', 'runner'}:
        return False
    hashes, runner = value['source_sha256'], value['runner']
    allowed = {'alphagsm', 'src/utils/query.py', 'tests/integration_tests/conftest.py',
               'tests/smoke_tests/ns2_workshop.py', 'tests/integration_tests/test_ns2server.py'}
    return (_matches(value['checkout_sha'], r'[a-f0-9]{40}')
            and (value['run_head_sha'] is None or _matches(value['run_head_sha'], r'[a-f0-9]{40}'))
            and isinstance(hashes, dict) and set(hashes) == allowed
            and all(_matches(digest, r'[a-f0-9]{64}') for digest in hashes.values())
            and isinstance(runner, dict) and set(runner) == {'run_id', 'run_attempt', 'job'}
            and all(runner[field] is None or _matches(runner[field], r'[0-9]{1,20}')
                    for field in ('run_id', 'run_attempt'))
            and (runner['job'] is None or _matches(runner['job'], r'[a-zA-Z0-9_-]{1,100}')))


def _campaign_context(env):
    if not isinstance(env, dict) or env.get('ALPHAGSM_CAMPAIGN_METADATA_ONLY') != '1':
        return None
    campaign, trial = env.get('ALPHAGSM_CAMPAIGN_ID'), env.get('ALPHAGSM_CAMPAIGN_TRIAL_ID')
    ordinal = env.get('ALPHAGSM_CAMPAIGN_TRIAL')
    case = env.get('PYTEST_CURRENT_TEST', '').rsplit(' (', 1)[0]
    if not (_matches(campaign, r'[a-f0-9]{32}') and _matches(trial, r'[a-f0-9]{32}')
            and ordinal in ('1', '2', '3') and case in (_ASA_CASE, _NS2_CASE)):
        return None
    source = _source_identity(env)
    if not _valid_provenance(source):
        return None
    return {'schema_version': 1, 'campaign_id': campaign, 'trial_id': trial,
            'logical_case': case, 'provenance': source}


def read_asa_installed_build(root):
    """Read only the exact ASA public manifest; executable and root are stat-only."""
    import stat

    unavailable = {'status': 'unavailable'}
    try:
        root = _safe_directory(root)
        path = root / 'steamapps/appmanifest_2430930.acf'
        # Path.open is retained for the bounded allowlisted manifest read. Check
        # its descriptor too; executable/configuration content is never opened.
        _safe_directory(path.parent)
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            return unavailable
        with path.open('rb') as handle:
            if os.fstat(handle.fileno()).st_size > 16384:
                return unavailable
            body = handle.read(16385)
        if len(body) > 16384:
            return unavailable
        text = body.decode('utf-8')
        tokens = re.findall(r'"([^"\\]*)"|([{}])', text)
        # Parse Valve's small quoted-key object format without searching nested
        # UserConfig for app/build fields or accepting duplicate public fields.
        position = 0

        def object_fields():
            nonlocal position
            fields = {}
            while position < len(tokens):
                quoted, brace = tokens[position]
                position += 1
                if brace == '}':
                    return fields
                if brace or quoted in fields or position >= len(tokens):
                    raise ValueError('Invalid manifest shape')
                value, marker = tokens[position]
                position += 1
                fields[quoted] = object_fields() if marker == '{' else value
                if marker not in ('', '{'):
                    raise ValueError('Invalid manifest value')
            raise ValueError('Incomplete manifest')

        if len(tokens) < 2 or tokens[0] != ('AppState', '') or tokens[1] != ('', '{'):
            return unavailable
        position = 2
        fields = object_fields()
        if position != len(tokens) or fields.get('appid') != '2430930' or not _matches(fields.get('buildid'), r'[0-9]{1,20}'):
            return unavailable
        executable = root / 'ShooterGame/Binaries/Win64/ArkAscendedServer.exe'
        _safe_directory(executable.parent)
        info = executable.lstat()
        if not stat.S_ISREG(info.st_mode):
            return unavailable
        directory = root.stat()
        return {'status': 'observed', 'module': 'arksurvivalascended', 'appid': 2430930,
                'build_id': fields['buildid'], 'install': {'device': directory.st_dev, 'inode': directory.st_ino},
                'executable': {'device': info.st_dev, 'inode': info.st_ino,
                               'size_bytes': info.st_size, 'mtime_ns': info.st_mtime_ns}}
    except (OSError, ValueError, UnicodeError, TypeError, RecursionError):
        return unavailable


def capture_asa_build(env, root, *, stock_no_mods=True):
    context = _campaign_context(env)
    if context is None or context['logical_case'] != _ASA_CASE or stock_no_mods is not True:
        return None
    record = dict(context, stream='installed-build', game_identity=read_asa_installed_build(root),
                  mod_identity={'status': 'stock_no_mods', 'workshop_appid': None, 'item_ids': []})
    return record if _write_campaign_rows(env, '.installed-build.jsonl', [record]) else None


def campaign_event(env, phase, *, command_id=None):
    context = _campaign_context(env)
    if context is None or phase not in ('readiness_complete', 'status_complete', 'target_query_begin'):
        return None
    if phase == 'target_query_begin' and not _matches(command_id, r'[a-f0-9]{32}'):
        return None
    record = dict(context, stream='campaign', phase=phase, command_id=command_id if phase == 'target_query_begin' else None,
                  trial=int(env['ALPHAGSM_CAMPAIGN_TRIAL']))
    # One stream preserves actual emission order independently of filesystem
    # enumeration. Validate retained context before atomically appending a row.
    try:
        directory = _safe_directory(env.get('ALPHAGSM_DIAGNOSTICS_DIR'), create=True)
        path = directory / (context['trial_id'] + '.campaign.jsonl')
        rows = []
        if path.exists() or path.is_symlink():
            lines = _read_plain(path, 65536).splitlines()
            if len(lines) >= 64:
                return None
            rows = [_parse_safe_json(line) for line in lines]
            if not all(_campaign_record_valid(row, context) for row in rows):
                return None
        rows.append(record)
        return record if _write_campaign_rows(env, '.campaign.jsonl', rows, replace=True) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def published_workshop_revision(details, *, item_id):
    """Published provider timestamp is not proof of a native downloaded revision."""
    unavailable = {'status': 'unavailable'}
    if (not isinstance(details, dict) or item_id != '129599221'
            or details.get('publishedfileid') != item_id or type(details.get('consumer_app_id')) is not int
            or details['consumer_app_id'] != 4920):
        return unavailable
    value = details.get('time_updated')
    if type(value) is not int or not 0 < value < 2**63:
        return unavailable
    return {'status': 'observed', 'kind': 'published_time_updated', 'value': value}


def capture_published_workshop_revision(env, details, *, item_id):
    context = _campaign_context(env)
    if context is None or context['logical_case'] != _NS2_CASE or item_id != '129599221':
        return None
    row = dict(context, stream='workshop-revision', workshop_appid=4920, item_id=item_id,
               published_revision=published_workshop_revision(details, item_id=item_id),
               downloaded_revision={'status': 'unavailable'})
    return row if _write_campaign_rows(env, '.workshop-revision.jsonl', [row]) else None


def _revision_valid(value):
    return (value == {'status': 'unavailable'} or
            isinstance(value, dict) and set(value) == {'status', 'kind', 'value'}
            and value['status'] == 'observed' and value['kind'] == 'published_time_updated'
            and type(value['value']) is int and 0 < value['value'] < 2**63)


def _native_valid(row):
    allowed = {'pid', 'comm', 'start_ticks', 'pid_namespace', 'observed_install_root',
               'game_identity', 'native_exit', 'crash_metadata'}
    if not isinstance(row, dict) or not set(row) <= allowed:
        return False
    if row.get('pid') is not None and (type(row['pid']) is not int or row['pid'] <= 0):
        return False
    if 'comm' in row and row['comm'] != 'server_linux':
        return False
    if 'start_ticks' in row and (type(row['start_ticks']) is not int or row['start_ticks'] < 0):
        return False
    if 'pid_namespace' in row and not _matches(row['pid_namespace'], r'pid:\[[0-9]{1,20}\]'):
        return False
    if 'observed_install_root' in row:
        root = row['observed_install_root']
        if not isinstance(root, str) or not root.startswith('/') or '..' in root.split('/') or len(root) > 4096:
            return False
    native = row.get('native_exit')
    if not isinstance(native, dict) or set(native) != {'status', 'signal', 'exit_code'}:
        return False
    signal, exit_code = native['signal'], native['exit_code']
    if native['status'] == 'unavailable':
        if signal is not None or exit_code is not None:
            return False
    elif native['status'] != 'observed' or (signal is None) == (exit_code is None):
        return False
    elif signal is not None and (type(signal) is not int or not 1 <= signal <= 127):
        return False
    elif exit_code is not None and (type(exit_code) is not int or not 0 <= exit_code <= 255):
        return False
    crashes = row.get('crash_metadata')
    if not isinstance(crashes, list) or len(crashes) > 16:
        return False
    for entry in crashes:
        if (not isinstance(entry, dict) or set(entry) != {'kind', 'present', 'size_bytes', 'mtime_ns'}
                or entry['kind'] not in ('core', 'stack', 'minidump') or entry['present'] is not True
                or any(type(entry[key]) is not int or entry[key] < 0 for key in ('size_bytes', 'mtime_ns'))):
            return False
    game = row.get('game_identity')
    if (not isinstance(game, dict) or set(game) != {'module', 'build_id', 'map', 'mod_ids', 'map_mod_validation'}
            or game['module'] != 'ns2server' or not _matches(game['build_id'], r'[0-9]{1,20}')
            or game['map'] is not None and not _matches(game['map'], r'ns2_[a-zA-Z0-9_-]{1,120}')
            or game['map_mod_validation'] != 'unavailable' or not isinstance(game['mod_ids'], list)
            or len(game['mod_ids']) > 32 or any(not _matches(item, r'[a-fA-F0-9]{1,16}') for item in game['mod_ids'])):
        return False
    return True


def _runtime_valid(value):
    allowed = {'status', 'effective_backend', 'container_name', 'game_image_id', 'native_exit_signal',
               'native_processes', 'family', 'state', 'resources'}
    if (not isinstance(value, dict) or not set(value) <= allowed or value.get('status') != 'observed'
            or value.get('effective_backend') != 'docker'
            or not _matches(value.get('container_name'), r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}')
            or not _matches(value.get('game_image_id'), r'sha256:[a-f0-9]{64}')
            or value.get('native_exit_signal') is not None
            or 'family' in value and value['family'] not in ('steamcmd-linux', 'wine-proton')):
        return False
    rows = value.get('native_processes', [])
    if not isinstance(rows, list) or len(rows) > 32 or not all(_native_valid(row) for row in rows):
        return False
    state = value.get('state', {})
    if not isinstance(state, dict) or not set(state) <= {'Status', 'Running', 'ExitCode', 'OOMKilled', 'Pid', 'StartedAt', 'FinishedAt'}:
        return False
    for key, item in state.items():
        if key in ('Running', 'OOMKilled') and type(item) is not bool:
            return False
        if key in ('ExitCode', 'Pid') and (type(item) is not int or item < 0):
            return False
        if key == 'Status' and item not in ('created', 'running', 'paused', 'restarting', 'removing', 'exited', 'dead'):
            return False
        if key in ('StartedAt', 'FinishedAt') and not _docker_utc_timestamp(item):
            return False
    return value.get('resources') is None or _resources_valid(value.get('resources', {}))


def _docker_utc_timestamp(value):
    """Accept bounded Docker UTC precision, including its year0001 sentinel."""
    from datetime import datetime

    if not _matches(value, r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z'):
        return False
    try:
        datetime.strptime(value[:19], '%Y-%m-%dT%H:%M:%S')
        return True
    except ValueError:
        return False


def _resources_valid(value):
    if not isinstance(value, dict) or not set(value) <= {'memory_total_kib', 'memory_available_kib', 'load_average'}:
        return False
    for key, item in value.items():
        if item is None:
            continue
        if key == 'load_average':
            if not isinstance(item, list) or len(item) != 3 or not all(_number(number) for number in item):
                return False
        elif type(item) is not int or item < 0:
            return False
    return True


def _stable_runtime_matches(observed, expected):
    """Compare selected identity, independently validating changing observations."""
    if not _runtime_valid(observed) or not _runtime_valid(expected):
        return False
    for key in ('effective_backend', 'container_name', 'game_image_id', 'family'):
        if observed.get(key) != expected.get(key):
            return False

    def identities(runtime):
        result = []
        for row in runtime.get('native_processes', []):
            game = row.get('game_identity', {})
            result.append((row.get('pid'), row.get('start_ticks'), row.get('pid_namespace'),
                           row.get('observed_install_root'), game.get('module'), game.get('build_id'),
                           game.get('map'), tuple(game.get('mod_ids', []))))
        return sorted(result, key=repr)

    return identities(observed) == identities(expected)


def _game_valid(value):
    return (isinstance(value, dict) and set(value) == {'game_appid', 'workshop_appid', 'item_id', 'map', 'build_id'}
            and type(value['game_appid']) is int and value['game_appid'] == 4940
            and type(value['workshop_appid']) is int and value['workshop_appid'] == 4920
            and value['item_id'] == '129599221' and value['map'] == 'ns2_jambi'
            and _matches(value['build_id'], r'[0-9]{1,20}'))


def validate_ns2_child_record(record, *, expected):
    """Reject the entire untrusted record; never project away unexpected fields."""
    from copy import deepcopy

    fields = {'schema_version', 'stream', 'campaign_id', 'trial_id', 'logical_case', 'probe_id', 'phase', 'attempt',
              'outcome', 'exception_category', 'http_status', 'docker_exit', 'elapsed_seconds', 'remaining_seconds',
              'map_matches', 'item_matches', 'provenance', 'selected_runtime', 'game_identity'}
    if (not isinstance(record, dict) or set(record) != fields or not isinstance(expected, dict)
            or type(record['schema_version']) is not int or record['schema_version'] != 1
            or record['stream'] != 'ns2-engine-http' or record['logical_case'] != _NS2_CASE
            or not _matches(record['campaign_id'], r'[a-f0-9]{32}') or not _matches(record['trial_id'], r'[a-f0-9]{32}')
            or not _matches(record['probe_id'], r'[a-f0-9]{32}')
            or not isinstance(record['phase'], str) or record['phase'] not in _PROBE_PHASES
            or not isinstance(record['outcome'], str) or record['outcome'] not in ('failed', 'succeeded')
            or type(record['attempt']) is not int or not 1 <= record['attempt'] <= 10000
            or not all(_number(record[key]) for key in ('elapsed_seconds', 'remaining_seconds'))
            or not _valid_provenance(record['provenance']) or not _runtime_valid(record['selected_runtime'])
            or not _game_valid(record['game_identity'])):
        return None
    for field in ('campaign_id', 'trial_id', 'logical_case', 'provenance', 'selected_runtime', 'game_identity'):
        if record[field] != expected.get(field):
            return None
    category = record['exception_category']
    if (record['outcome'] == 'succeeded' and category is not None
            or record['outcome'] == 'failed' and (not isinstance(category, str) or category not in _PROBE_CATEGORIES)):
        return None
    if any(record[key] is not None and type(record[key]) is not bool for key in ('map_matches', 'item_matches')):
        return None
    http, docker = record['http_status'], record['docker_exit']
    if http is not None and (type(http) is not int or not 100 <= http <= 599):
        return None
    if docker is not None and (type(docker) is not int or not 0 <= docker <= 255):
        return None
    return deepcopy(record)


class Ns2ProbeRecorder:
    """Call-local bounded records, with a retained failure for each fixed phase."""

    def __init__(self, env, *, selected_runtime=None, game_identity=None, published_revision=None):
        from copy import deepcopy

        self.env = dict(env)
        self.context = _campaign_context(env)
        self.events = []
        self.last_failure_by_phase = {}
        self.published_revision = {'status': 'unavailable'}
        if selected_runtime is None:
            selected_runtime = _selected_runtime(env, {'processes': [], 'resources': {}})
        if game_identity is None and isinstance(selected_runtime, dict):
            builds = {row.get('game_identity', {}).get('build_id') for row in selected_runtime.get('native_processes', [])
                      if isinstance(row, dict)}
            if len(builds) == 1:
                game_identity = {'game_appid': 4940, 'workshop_appid': 4920, 'item_id': '129599221',
                                 'map': 'ns2_jambi', 'build_id': next(iter(builds))}
        self.runtime, self.game = deepcopy(selected_runtime), deepcopy(game_identity)
        self.enabled = (self.context is not None and self.context['logical_case'] == _NS2_CASE
                        and _runtime_valid(self.runtime) and _game_valid(self.game))
        if _revision_valid(published_revision):
            self.published_revision = deepcopy(published_revision)
        elif self.enabled:
            directory = Path(env['ALPHAGSM_DIAGNOSTICS_DIR'])
            for path in list(directory.glob('*.workshop-revision.jsonl'))[:16]:
                try:
                    row = _parse_safe_json(_read_plain(path, 16384))
                    if (_workshop_record_valid(row, self.context)
                            and row['published_revision']['status'] == 'observed'):
                        self.published_revision = row['published_revision']
                except (OSError, ValueError, TypeError):
                    continue

    def expected(self):
        return dict(self.context or {}, selected_runtime=self.runtime, game_identity=self.game)

    def record(self, phase, outcome, *, probe_id, attempt, elapsed, remaining, http_status=None,
               docker_exit=None, exception_category=None, map_matches=None, item_matches=None):
        if not self.enabled:
            return None
        row = dict(self.context, stream='ns2-engine-http', probe_id=probe_id, phase=phase, outcome=outcome,
                   attempt=attempt, elapsed_seconds=elapsed, remaining_seconds=remaining, http_status=http_status,
                   docker_exit=docker_exit, exception_category=exception_category, map_matches=map_matches,
                   item_matches=item_matches, selected_runtime=self.runtime, game_identity=self.game)
        row = validate_ns2_child_record(row, expected=self.expected())
        if row is None:
            return None
        row.update(published_revision=self.published_revision, downloaded_revision={'status': 'unavailable'})
        self.events.append(row)
        self.events = self.events[-64:]
        if outcome == 'failed':
            self.last_failure_by_phase[phase] = row
        # Preserve each phase's last failure even when successful attempts fill
        # the bounded history. The final stream is a bounded metadata snapshot.
        retained = list(self.last_failure_by_phase.values())
        for item in reversed(self.events):
            if item not in retained and len(retained) < 64:
                candidate = retained + [item]
                if len(json.dumps(candidate, allow_nan=False).encode()) <= 63000:
                    retained.append(item)
        _write_campaign_rows(self.env, '.ns2-engine-http.jsonl', retained, replace=True)
        return row

    def snapshot(self):
        from copy import deepcopy

        return deepcopy({'events': self.events, 'last_failure_by_phase': self.last_failure_by_phase})


def _workshop_record_valid(row, expected):
    fields = {'schema_version', 'stream', 'campaign_id', 'trial_id', 'logical_case', 'provenance',
              'workshop_appid', 'item_id', 'published_revision', 'downloaded_revision'}
    return (isinstance(row, dict) and set(row) == fields and type(row['schema_version']) is int
            and row['schema_version'] == 1 and row['stream'] == 'workshop-revision'
            and all(row[key] == expected.get(key) for key in ('campaign_id', 'trial_id', 'logical_case', 'provenance'))
            and row['logical_case'] == _NS2_CASE and type(row['workshop_appid']) is int and row['workshop_appid'] == 4920
            and row['item_id'] == '129599221' and _revision_valid(row['published_revision'])
            and row['downloaded_revision'] == {'status': 'unavailable'})


def metadata_artifact_paths(directory, *, expected):
    """Select only bounded complete streams after strict identity/schema checks."""
    from itertools import islice

    result = []
    if not isinstance(expected, dict):
        return result
    try:
        directory = _safe_directory(directory)
        # Earlier readiness protocol files are not part of the selected target.
        # Bound directory enumeration without charging those rows to its budget.
        candidates = list(islice(directory.iterdir(), 4097))
        if len(candidates) > 4096:
            return []
        campaign_rows = []
        new_paths = [path for path in candidates if path.name.endswith((
            '.ns2-engine-http.jsonl', '.campaign.jsonl', '.installed-build.jsonl', '.workshop-revision.jsonl'))]
        if len(new_paths) > 128:
            return []
        for path in sorted(new_paths):
            try:
                lines = _read_plain(path, 65536).splitlines()
                if not 1 <= len(lines) <= 64:
                    continue
                rows = [_parse_safe_json(line) for line in lines]
                if all(_campaign_record_valid(row, expected) for row in rows):
                    result.append(path)
                    campaign_rows.extend(row for row in rows if row.get('stream') == 'campaign')
            except (OSError, ValueError, TypeError, KeyError):
                continue
        target = expected.get('target_command_id')
        if not _matches(target, r'[a-f0-9]{32}') or expected.get('logical_case') != _ASA_CASE:
            return result
        anchors = [row for row in campaign_rows if row['phase'] == 'target_query_begin' and row['command_id'] == target]
        if len(anchors) != 1:
            return result
        target_paths = [path for path in candidates if path.name.startswith(target + '-')
                        and path.name.endswith(('.protocol.jsonl', '.failure.jsonl'))]
        if len(target_paths) > 64:
            return result
        pending, row_count = [], 0
        for path in sorted(target_paths):
            protocol = path.name.endswith('.protocol.jsonl')
            try:
                lines = _read_plain(path, 16384 if protocol else 65536).splitlines()
                row_count += len(lines)
                if row_count > 64:
                    return result
                if not 1 <= len(lines) <= (16 if protocol else 64):
                    continue
                rows = [_parse_safe_json(line) for line in lines]
                pending.append((path, protocol, rows))
            except (OSError, ValueError, TypeError):
                continue
        protocol_paths, executions = [], set()
        for path, protocol, rows in pending:
            if protocol and all(_target_protocol_valid(row, path.name, expected) for row in rows):
                protocol_paths.append(path)
                executions.update(row['execution_id'] for row in rows)
        result.extend(protocol_paths)
        for path, protocol, rows in pending:
            if not protocol and all(_target_failure_valid(row, path.name, expected, executions) for row in rows):
                result.append(path)
    except (OSError, ValueError, TypeError, KeyError):
        return []
    return result


def _target_protocol_valid(row, filename, expected):
    fields = {'schema_version', 'command_id', 'execution_id', 'protocol', 'operation', 'stage', 'status',
              'exception_category', 'elapsed_seconds', 'remaining_seconds', 'checkout_sha', 'source_sha256'}
    if (not isinstance(row, dict) or set(row) != fields or type(row['schema_version']) is not int
            or row['schema_version'] != 1 or row['command_id'] != expected['target_command_id']
            or not _matches(row['execution_id'], r'[a-f0-9]{32}')
            or filename != row['command_id'] + '-' + row['execution_id'] + '.protocol.jsonl'
            or row['protocol'] != 'source_rcon' or row['operation'] != 'query'
            or row['stage'] not in ('connect', 'auth_header', 'auth_body', 'auth_confirmation', 'command_send', 'response_completion')
            or row['status'] not in ('completed', 'failed')
            or not all(_number(row[key]) for key in ('elapsed_seconds', 'remaining_seconds'))
            or row['checkout_sha'] != expected['provenance']['checkout_sha']
            or row['source_sha256'] != expected['provenance']['source_sha256']['src/utils/query.py']):
        return False
    return (row['exception_category'] is None if row['status'] == 'completed' else
            row['exception_category'] in ('timeout', 'transport', 'protocol', 'incomplete', 'authentication',
                                           'framing', 'request_id', 'response_limit'))


def _target_failure_valid(row, filename, expected, executions):
    fields = {'schema_version', 'command_id', 'operation', 'phase', 'exception_category', 'failure_reason',
              'elapsed_seconds', 'remaining_seconds', 'provenance', 'runtime', 'resources',
              'protocol_evidence', 'readiness_timeline'}
    target = expected['target_command_id']
    if (not isinstance(row, dict) or set(row) != fields or type(row['schema_version']) is not int
            or row['schema_version'] != 1 or row['command_id'] != target
            or not re.fullmatch(re.escape(target) + r'-[a-f0-9]{32}\.failure\.jsonl', filename)
            or row['operation'] != 'query' or row['phase'] not in ('command', 'before_cleanup')
            or row['exception_category'] not in ('exit_status', 'timeout', 'os_error', 'assertion', 'unknown')
            or row['failure_reason'] not in ('deadline_expired', 'runtime_stopped', 'command_failed', 'lifecycle_assertion', 'unknown')
            or not all(row[key] is None or _number(row[key]) for key in ('elapsed_seconds', 'remaining_seconds'))
            or row['provenance'] != expected['provenance'] or not _valid_provenance(row['provenance'])
            or not _stable_runtime_matches(row['runtime'], expected.get('selected_runtime'))
            or not _resources_valid(row['resources'])):
        return False
    evidence = row['protocol_evidence']
    if (not isinstance(evidence, dict) or set(evidence) != {'status', 'execution_ids', 'server_silence'}
            or evidence['server_silence'] is not None or not isinstance(evidence['execution_ids'], list)
            or len(evidence['execution_ids']) > 16
            or any(not _matches(item, r'[a-f0-9]{32}') for item in evidence['execution_ids'])
            or len(set(evidence['execution_ids'])) != len(evidence['execution_ids'])):
        return False
    if evidence['status'] == 'observed':
        if not evidence['execution_ids'] or not set(evidence['execution_ids']) <= executions:
            return False
    elif evidence['status'] != 'unavailable' or evidence['execution_ids']:
        return False
    timeline = row['readiness_timeline']
    if not isinstance(timeline, list) or len(timeline) > 64:
        return False
    return all(isinstance(item, dict) and set(item) == {'operation', 'outcome', 'elapsed_seconds'}
               and item['operation'] in ('info', 'doctor')
               and item['outcome'] in ('succeeded', 'failed', 'stopped', 'unavailable', 'timeout')
               and _number(item['elapsed_seconds']) for item in timeline)


def _campaign_record_valid(row, expected):
    if not isinstance(row, dict) or not _valid_provenance(row.get('provenance')):
        return False
    stream = row.get('stream')
    base = {'schema_version', 'stream', 'campaign_id', 'trial_id', 'logical_case', 'provenance'}
    if (type(row.get('schema_version')) is not int or row['schema_version'] != 1
            or not all(row.get(key) == expected.get(key) for key in ('campaign_id', 'trial_id', 'logical_case', 'provenance'))):
        return False
    if stream == 'ns2-engine-http':
        child = dict(row)
        for key in ('published_revision', 'downloaded_revision'):
            child.pop(key, None)
        return (_stable_runtime_matches(row.get('selected_runtime'), expected.get('selected_runtime'))
                and validate_ns2_child_record(child, expected=dict(expected, selected_runtime=row['selected_runtime'])) is not None
                and ('published_revision' not in row or _revision_valid(row['published_revision']))
                and ('downloaded_revision' not in row or row['downloaded_revision'] == {'status': 'unavailable'}))
    if stream == 'workshop-revision':
        return _workshop_record_valid(row, expected)
    if stream == 'campaign':
        return (set(row) == base | {'trial', 'phase', 'command_id'}
                and type(row['trial']) is int and row['trial'] in (1, 2, 3)
                and row['phase'] in ('readiness_complete', 'status_complete', 'target_query_begin')
                and (_matches(row['command_id'], r'[a-f0-9]{32}') if row['phase'] == 'target_query_begin' else row['command_id'] is None))
    if stream == 'installed-build':
        game = row.get('game_identity')
        if (set(row) != base | {'game_identity', 'mod_identity'} or row['logical_case'] != _ASA_CASE
                or not isinstance(game, dict) or set(game) != {'status', 'module', 'appid', 'build_id', 'install', 'executable'}
                or game['status'] != 'observed' or game['module'] != 'arksurvivalascended'
                or type(game['appid']) is not int or game['appid'] != 2430930
                or not _matches(game['build_id'], r'[0-9]{1,20}')
                or row['mod_identity'] != {'status': 'stock_no_mods', 'workshop_appid': None, 'item_ids': []}
                or game != expected.get('game_identity')):
            return False
        return all(isinstance(game[key], dict) and set(game[key]) == fields
                   and all(type(item) is int and item >= 0 for item in game[key].values())
                   for key, fields in (('install', {'device', 'inode'}),
                                       ('executable', {'device', 'inode', 'size_bytes', 'mtime_ns'})))
    return False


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
        launch_path = Path(directory) / ('launch-runtime-' + key + '.json')
        launch = (_parse_safe_json(_read_plain(launch_path, 32768))
                  if env.get('ALPHAGSM_CAMPAIGN_METADATA_ONLY') == '1' else _bounded_json(launch_path))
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
