"""Test-only frozen entry point for the maintained installation image guard."""
import json
import os
from pathlib import Path
import sys
import time

# Freeze the exact production module without importing the normal CLI profile.
from update_transaction import file_sha256, running_image_sha256


def main():
    image = Path(sys.executable).resolve(strict=True)
    observed = running_image_sha256()
    assert observed == file_sha256(image)
    report = {'frozen': bool(getattr(sys, 'frozen', False)), 'imageSha256': observed}
    assert report['frozen']
    if len(sys.argv) == 3 and sys.argv[1] == 'stale':
        stage = Path(sys.argv[2])
        (stage/'ready').write_text('mapped', encoding='utf-8')
        deadline = time.monotonic()+15
        while not (stage/'continue').exists():
            if time.monotonic() > deadline:
                raise TimeoutError('parent did not complete stale-path scenario')
            time.sleep(0.02)
    else:
        # Windows keeps its mapped executable open. A different sys.executable
        # path must still fail the native kernel identity check.
        sys.executable = sys.argv[1]
    try:
        running_image_sha256()
    except ValueError:
        report['stalePathRejected'] = True
    else:
        raise AssertionError('guard accepted a path that is not the running image')
    print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
