"""Build a tiny onefile fixture and exercise the actual native image guard."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def main():
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix='updater-native-') as directory:
        stage = Path(directory)
        source = Path(__file__).with_name('frozen_update_transaction_probe.py')
        subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
                        '--onefile', '--name', 'updater-transaction',
                        '--paths', str(root/'src/core'), '--paths', str(root/'src'),
                        '--distpath', str(stage/'dist'), '--workpath', str(stage/'work'),
                        '--specpath', str(stage), str(source)], check=True, timeout=240)
        image = stage/'dist'/('updater-transaction.exe' if os.name == 'nt' else 'updater-transaction')
        unrelated = stage/'different-image'
        unrelated.write_bytes(b'newer installed image C')
        result = subprocess.run([str(image), str(unrelated)], check=True, capture_output=True,
                                text=True, timeout=30)
        report = json.loads(result.stdout)
        assert report['frozen'] and report['stalePathRejected']
        print('Frozen native mapped-image acceptance:', result.stdout.strip(), flush=True)
        if os.name != 'nt':
            # Replace the real pathname while this image remains mapped, exactly
            # the stale process left behind by an earlier completed POSIX update.
            process = subprocess.Popen([str(image), 'stale', str(stage)], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic()+15
                while not (stage/'ready').exists() and process.poll() is None and time.monotonic()<deadline:
                    time.sleep(0.02)
                assert (stage/'ready').exists(), process.communicate(timeout=1)
                unrelated.replace(image)
                (stage/'continue').touch()
                stdout, stderr = process.communicate(timeout=20)
                assert process.returncode == 0, stdout+stderr
                assert json.loads(stdout)['stalePathRejected']
                assert image.read_bytes() == b'newer installed image C'
                print('Actual replaced-path frozen rejection:', stdout.strip(), flush=True)
            finally:
                (stage/'continue').touch()
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)


if __name__ == '__main__':
    main()
