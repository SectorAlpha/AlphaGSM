"""Emit only the selected runtime's observed process state, never server secrets."""
import contextlib
import io


def inspect(server_id):
    # Runtime imports and module initialization may print diagnostics. Keep the
    # structured result free of arbitrary log lines and configuration values.
    with contextlib.redirect_stdout(io.StringIO()):
        from server.server import Server
        from server.runtime import get_runtime
        server = Server(server_id)
        runtime = get_runtime(server)
        running = runtime.is_running(server)
    if not isinstance(running, bool):
        raise RuntimeError("Runtime did not return a verified boolean state")
    return {"running": running, "runtime": getattr(runtime, "runtime_name", "unknown")}
