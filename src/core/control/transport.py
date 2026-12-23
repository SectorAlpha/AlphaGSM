"""Bounded local JSON transport with separate owner and client listeners."""
import json
import os
from pathlib import Path
import socketserver
import stat
import threading

from .errors import ControlError

MAX_REQUEST = 65536


def envelope(error):
    if not isinstance(error, ControlError):
        error = ControlError("unavailable")
    return {"ok": False, "error": {"code": error.code, "message": error.message}}


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(2)
        try:
            data = self.rfile.readline(MAX_REQUEST + 1)
            if len(data) > MAX_REQUEST or not data.endswith(b"\n"):
                raise ControlError("invalid_request")
            request = json.loads(data)
            if isinstance(request, dict) and request.get("operation") == "logs.follow":
                self.server.broker.follow(request, self.write_record, owner=self.server.owner)
            else:
                result = self.server.broker.dispatch(request, owner=self.server.owner)
                self.write_record({"ok": True, "result": result})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            try:
                self.write_record(envelope(error))
            except OSError:
                pass

    def write_record(self, value):
        self.wfile.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
        self.wfile.flush()


class ControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Authority belongs to the receiving listener, never request metadata."""
    daemon_threads = False
    block_on_close = True
    request_queue_size = 16

    def __init__(self, path, broker, owner=False):
        self.broker, self.owner = broker, owner
        self.slots = threading.BoundedSemaphore(32)
        self.bound_identity = None
        path = os.path.abspath(path)
        parent = Path(path).parent
        if parent.is_symlink() or not parent.is_dir():
            raise ControlError("unavailable")
        if owner and parent.stat().st_mode & 0o077:
            raise ControlError("unavailable")
        # Never unlink an existing socket: another broker may still own it.
        if os.path.lexists(path):
            raise ControlError("conflict")
        super().__init__(path, _Handler)
        os.chmod(path, 0o600)
        info = os.lstat(path)
        self.bound_identity = (info.st_dev, info.st_ino)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self):
        super().server_close()
        try:
            info = os.lstat(self.server_address)
            if stat.S_ISSOCK(info.st_mode) and (info.st_dev, info.st_ino) == self.bound_identity:
                os.unlink(self.server_address)
        except FileNotFoundError:
            pass
