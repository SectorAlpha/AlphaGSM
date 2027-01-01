"""Exercise the first shared download as an ordinary operator."""
from pathlib import Path
import sys

sys.path.insert(0, "/usr/local/lib/alphagsm/src")
from downloader import getpath

path = Path(getpath("url", ["file:///tmp/install-payload.txt", "payload.txt"]))
assert (path / "payload.txt").read_text() == "system-install fixture\n"
assert path.owner() == "alphagsm"
print(path)
