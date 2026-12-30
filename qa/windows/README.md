# Test AlphaGSM in Windows Sandbox

This kit lets you try an AlphaGSM build on your own Windows PC without
installing it on your PC. Everything runs inside Windows Sandbox, Microsoft's
built-in throwaway copy of Windows, and is deleted when you close it. You need
nothing else: no Python, no admin rights for the scripts, and no network.

The kit is three short files you can read before you run them:

| File | Runs where | What it does |
| --- | --- | --- |
| `AlphaGSM-QA.wsb` | Windows Sandbox settings | Network, clipboard, microphone, camera, printers and GPU off. Maps three folders, two of them read-only |
| `Start-AlphaGSMQA.ps1` | Your PC | Checks the installer, prepares `C:\AlphaGSM-QA`, then opens the sandbox |
| `guest\Invoke-AlphaGSMQAGuest.ps1` | Inside the sandbox | Checks the installer again, installs it, checks it starts, writes results |

## Before you start

- Windows 10 or 11 **Pro, Enterprise or Education**. Home has no Windows Sandbox.
- Turn on **Windows Sandbox** in *Turn Windows features on or off*, then restart.
- From whoever sent you the build, get two things through a different channel
  from the download, such as a direct message:
  - the installer's **SHA-256**
  - how it is signed: a publisher thumbprint, a test certificate file, or
    "unsigned". Windows builds are unsigned until code signing is approved.

## Run it

1. Download the kit folder and the installer. Do not put the installer in the kit folder.
2. Open PowerShell in the kit folder and run one of these:

   ```powershell
   # Unsigned build: only the SHA-256 identifies it.
   powershell -ExecutionPolicy Bypass -File .\Start-AlphaGSMQA.ps1 -Installer C:\Downloads\alphagsm-desktop-0.2.0-windows-x86_64-Setup.exe -Sha256 <hash> -AllowUnsigned

   # Signed build: the signature must be valid and from this publisher.
   powershell -ExecutionPolicy Bypass -File .\Start-AlphaGSMQA.ps1 -Installer <file> -Sha256 <hash> -Publisher <40-character thumbprint>

   # Test-signed build: the test certificate is trusted inside the sandbox only.
   powershell -ExecutionPolicy Bypass -File .\Start-AlphaGSMQA.ps1 -Installer <file> -Sha256 <hash> -Certificate .\test-signing.cer
   ```

   `-ExecutionPolicy Bypass` applies to this one command only. It does not
   change your PC's settings.

3. Windows Sandbox opens and the guest script runs by itself. It installs the
   build, starts it and takes a screenshot. Then it opens the results folder.
   You can keep testing by hand inside the sandbox.
4. Close Windows Sandbox when you are done. Everything inside it is deleted.

The script refuses to continue if:

- the SHA-256 does not match
- the signature does not match the choice you made
- the installer name is unusual
- `C:\AlphaGSM-QA` already exists and was not made by this kit (use `-Root` to choose another folder)

## What to send back

Send the newest `C:\AlphaGSM-QA\results\run-<time>` folder. It contains:

- `summary.txt` and `summary.json`: each step and whether it passed
- `transcript.txt`: everything the guest script printed
- `install-msi.log` for MSI installers, and the app's own log files if it wrote any
- `desktop-started.png`: a screenshot taken after the app started

Nothing in it comes from your PC. The sandbox starts as a clean Windows with no
access to your files apart from the three mapped folders.

## What this protects, and what it does not

- **Your files:** the sandbox sees only `kit` and `input` (read-only) and
  `results`. It cannot see your Downloads, documents, browser or SSH keys.
- **Your network:** off by default. Pass `-Network` only when you were asked to
  connect to a specific test server. Windows Sandbox cannot limit the network to
  one address: with `-Network` the build can reach anything your PC can.
- **Your Windows trust settings:** never changed. A `-Certificate` is imported
  inside the sandbox only.
- **The results folder:** the one thing the sandbox can write to your PC. Treat
  its contents as untrusted: open the text files and pictures, but do not run
  anything from it.
- **Limits:** Windows Sandbox shares your PC's hypervisor and kernel-level
  virtualisation. It is a strong boundary for testing, not the same as a
  separate computer. Memory is capped with `-MemoryMB` (default 4096). CPU and
  disk are not capped.
- **AlphaGSM Desktop needs Microsoft Edge WebView2.** Recent Windows includes
  it. If the sandbox lacks it and networking is off, the install or start step
  fails, and `summary.txt` reports the WebView2 version it found.

## For maintainers

`alphagsm qa wsb` and `qa windows-launch` remain the Python route on machines
with AlphaGSM installed. This kit is the PowerShell equivalent for testers, who
usually have no Python on Windows. `tests/windows_qa/Test-WindowsQAKit.ps1` runs
on Windows PowerShell 5.1 and PowerShell 7 in CI. It checks parsing, the
generated `.wsb` against the shipped file, the folder and installer checks, and
that the guest stops before installing on a hash or signature mismatch. GitHub's
hosted runners cannot start Windows Sandbox, so no CI run claims a sandbox
acceptance test.
