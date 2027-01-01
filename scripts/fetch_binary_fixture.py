#!/usr/bin/env python3
"""Fetch the immutable Minecraft acceptance fixture and verify its upstream hash."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.https_acquisition import Acquisition

SHA1 = "64bb6d763bed0a9f1d632ec347938594144943ed"
URL = f"https://piston-data.mojang.com/v1/objects/{SHA1}/server.jar"
FIXTURE_TIMEOUT = 120


def main(destination):
    acquisition = Acquisition("fixture", FIXTURE_TIMEOUT)
    path = Path(destination)
    if path.exists():
        if hashlib.sha1(path.read_bytes()).hexdigest() != SHA1:
            raise ValueError(str(acquisition.error("cached-checksum")))
        acquisition.check_deadline()
        return

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = acquisition.fetch(URL)
    if hashlib.sha1(payload).hexdigest() != SHA1:
        raise ValueError(str(acquisition.error("checksum")))
    acquisition.check_deadline()

    # The network worker never sees the path. Close before replacing on Windows.
    temporary = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temporary:
            temporary.write(payload)
        acquisition.check_deadline()
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


if __name__ == "__main__":
    main(sys.argv[1])
