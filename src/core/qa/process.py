"""Bounded native tool replies on platforms where pipe selectors are unavailable."""
import os
import subprocess
import threading


def bounded_tool(argv, timeout=30, budget=1048576):
    if not 1 <= budget <= 1048576 or not 0 < timeout <= 120:
        raise ValueError('invalid-tool-budget')
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, bufsize=0)
    chunks, failed = [], threading.Event()

    def read():
        total = 0
        try:
            while True:
                chunk = os.read(child.stdout.fileno(), min(8192, budget + 1 - total))
                if not chunk:
                    return
                total += len(chunk)
                if total > budget:
                    raise ValueError('tool-output-unavailable')
                chunks.append(chunk)
        except (OSError, ValueError):
            failed.set()
            if child.poll() is None:
                try:
                    child.kill()
                except OSError:
                    pass

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise ValueError('tool-output-unavailable') from error
        reader.join(5)
        if reader.is_alive() or failed.is_set():
            raise ValueError('tool-output-unavailable')
        return subprocess.CompletedProcess(argv, child.returncode,
                                           b''.join(chunks).decode('utf-8', errors='replace'), '')
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        reader.join(5)
        child.stdout.close()
