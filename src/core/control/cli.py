"""Owner daemon and stdin-only client proxy; no credentials in argv."""
import argparse
import json
import os
from pathlib import Path
import socket
import stat
import signal
import sys
import threading

from utils.state_io import make_state_dirs
from .errors import ControlError


def _default_state():
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "alphagsm" / "control"


def _private_directory(path):
    make_state_dirs(path)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise ControlError("unavailable")


def _serve(args):
    if sys.platform != "linux":
        raise ControlError("unsupported")
    import fcntl
    from .runtime import DockerExecutor
    from .service import Broker
    from .store import Store
    from .transport import ControlServer
    state = Path(args.state).absolute()
    _private_directory(state)
    clients = state / "clients"
    _private_directory(clients)
    lock_fd = os.open(state / "daemon.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    servers, threads = [], []
    broker = None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Reconcile socket files only after exclusive ownership of the daemon lock.
        for path in (state / "owner.sock", clients / "control.sock"):
            if os.path.lexists(path):
                info = os.lstat(path)
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise ControlError("conflict")
                os.unlink(path)
        def terminate(_signum, _frame):
            raise KeyboardInterrupt()
        signal.signal(signal.SIGTERM, terminate)
        store = Store(state / "registry.sqlite3")
        # Recovery happens only after exclusive daemon ownership is established.
        store.recover_jobs()
        broker = Broker(store, DockerExecutor())
        for path, owner in ((state / "owner.sock", True), (clients / "control.sock", False)):
            servers.append(ControlServer(str(path), broker, owner=owner))
        for server in servers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            threads.append(thread)
        # No secret-bearing startup messages: callers already know the paths.
        while all(thread.is_alive() for thread in threads):
            threads[0].join(1)
    except BlockingIOError as error:
        raise ControlError("conflict") from error
    finally:
        for server in servers[:len(threads)]:
            server.shutdown()
        if broker:
            broker.close()
        for server in servers:
            server.server_close()
        os.close(lock_fd)
    return 0


def _request(args):
    if not hasattr(socket, "AF_UNIX"):
        raise ControlError("unsupported")
    data = sys.stdin.buffer.readline(65537)
    if len(data) > 65536 or not data.endswith(b"\n"):
        raise ControlError("invalid_request")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise ControlError("invalid_request") from error
    if not isinstance(value, dict):
        raise ControlError("invalid_request")
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(70)
        connection.connect(args.socket)
        connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
        received, failed = 0, False
        with connection.makefile("rb") as source:
            while True:
                line = source.readline(1048577)
                if not line:
                    break
                received += len(line)
                if len(line) > 1048576 or received > 2 * 1048576:
                    raise ControlError("output_limit")
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict) or not isinstance(record.get("ok"), bool):
                        raise ValueError()
                except (ValueError, UnicodeError) as error:
                    raise ControlError("unavailable") from error
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                failed = failed or not record["ok"]
        if not received:
            raise ControlError("unavailable")
    return 1 if failed else 0


def dispatch(arguments):
    """Return None for a legacy server named control."""
    if not arguments or arguments[0] not in {"serve", "request", "capabilities"}:
        return None
    if arguments == ["capabilities"]:
        print(json.dumps({"protocolVersion": 1, "delegation": True,
                          "nodeRuntime": ["linux"], "transport": "unix-stdin-json"}))
        return 0
    parser = argparse.ArgumentParser(prog="alphagsm control")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--state", default=str(_default_state()))
    request = commands.add_parser("request")
    request.add_argument("--socket", required=True)
    args = parser.parse_args(arguments)
    try:
        return _serve(args) if args.command == "serve" else _request(args)
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        failure = error if isinstance(error, ControlError) else ControlError("unavailable")
        print(json.dumps({"ok": False, "error": {"code": failure.code, "message": failure.message}}), flush=True)
        return 1
