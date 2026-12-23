# Standalone AlphaGSM

The release executable contains AlphaGSM and its Python runtime. You do not need
a Python installation or a source checkout. Game servers still need their own
runtime, such as Java, SteamCMD, or Docker, and some require accounts or owned
files. Use the matching game guide for those prerequisites.

Download the executable for your operating system and processor from
[GitHub Releases](https://github.com/SectorAlpha/AlphaGSM/releases). Keep its
`.sha256` file if you want to verify the download. On Linux/macOS, rename the
executable to `alphagsm` and make it executable:

```bash
chmod +x alphagsm
./alphagsm --version
./alphagsm --help
```

On Windows, rename it to `alphagsm.exe` and run it from PowerShell:

```powershell
.\alphagsm.exe --version
.\alphagsm.exe --help
```

Choose a directory you can write to for your server files. AlphaGSM keeps user
settings under `~/.alphagsm` on Linux/macOS or `%LOCALAPPDATA%\alphagsm` on
Windows. The executable directory can be read-only. An optional `alphagsm.conf`
beside the executable supplies system defaults; it is not required for first
run. If you explicitly set `ALPHAGSM_CONFIG_LOCATION`, that file must exist.
Save configuration files as UTF-8; an optional byte-order mark is accepted.

For example, after installing the Java version required by Minecraft:

```bash
./alphagsm mymc create minecraft.vanilla
./alphagsm mymc setup -n -l 25565 "$HOME/minecraft-server"
./alphagsm mymc start
./alphagsm mymc query
./alphagsm mymc info --json
./alphagsm mymc stop
```

On Windows, use `.\alphagsm.exe` and a Windows server directory instead. Read
Minecraft's license before using `-n` to accept it. The subprocess backend
supports console commands and graceful shutdown across separate terminal
invocations without installing screen or tmux. Its `connect` command displays
logs; use `send` for console input. Unix cron activation requires cron; Windows
startup scheduling is not supplied by these binaries.

After an upgrade, subprocess servers started by an older AlphaGSM version
remain visible and stoppable through their existing PID files. Restart each
server with the updated manager to enable persistent console input. Until then,
stopping retains the older backend's signal/kill behavior.

## Platform coverage

The binary workflow builds and tests these explicit targets using
[GitHub-hosted runner labels](https://docs.github.com/en/actions/reference/runners/github-hosted-runners):

| Artifact | Build/test baseline |
| --- | --- |
| linux-X64 | Ubuntu 22.04, x86-64 |
| linux-ARM64 | Ubuntu 24.04, ARM64 |
| windows-X64 | Windows Server 2022, x86-64 |
| windows-ARM64 | Windows 11, ARM64 |
| macos-ARM64 | macOS 15, Apple Silicon |
| macos-X64 | macOS 15, Intel |

These are validation targets, not a claim that all games work on every target.
Only successful CI for the release commit establishes that release's binary
coverage. The full game-server matrix retains Ubuntu 24.04 as its baseline.
Linux artifacts require compatible glibc; Alpine/musl and older baselines are
not covered. Windows ARM64 uses a native ARM64 Python build and Microsoft Java
21 in CI; successful execution of an x64 binary under emulation does not satisfy
that target's executable-header check.

Each binary evidence artifact contains `acceptance.json` with the executable's
actual OS/processor, SHA-256 and completed checks. Minecraft acceptance includes
live non-ASCII console input, ordinary restart, and verified
shutdown. A resources-only run is identified separately and does not claim a
game lifecycle passed. CI artifacts are unsigned review builds; signed releases
are published only by the validated tag workflow.

A required Linux x86-64 job also downloads the just-built executable and uses it
to install and run Team Fortress 2 through SteamCMD and GNU screen. It checks
real A2S responses, console input before and after restart, and shutdown. This
does not establish TF2 hosting support on Windows, macOS, or ARM64. The job keeps
only command logs and acceptance evidence; Valve's server files are not uploaded.

Docker-capable modules can use the Docker runtime when the host has a working
Docker daemon and compatible container architecture. The executable includes
the repository's runtime image build files so the default image fallback does
not require a checkout. Initial image builds require network access and space.

## Game compatibility

AlphaGSM checks game-specific OS and processor declarations before installation
and startup. It also checks the actual executable before launching: Windows
cannot directly run a Linux ELF server, for example. Choose a supported build
or a compatible Docker runtime when the check rejects a launch. Wine/Proton
remains available where the module supports that path on Linux.

Docker compatibility depends on the daemon's OS. A Windows machine using Linux
containers can run the supported Linux image families; Windows-container mode
cannot. Games without verified platform declarations remain marked unknown.
The current TF2 process integration is Linux-only; its Docker path uses Linux
containers. The shared SteamCMD installer also requires a Linux manager host.
For those installs on Windows, run AlphaGSM itself in the manager container;
selecting Docker only for the game does not change where installation runs.

## Updates and diagnostics

The operator walkthrough for game-server `update` and AlphaGSM `self-update`
is [Updating Servers And AlphaGSM](updating.md).

```bash
./alphagsm self-update --check
./alphagsm self-update
./alphagsm mymc doctor --json
```

Self-update verifies the download checksum and stages replacement beside the
installed executable. The directory must be writable. On Windows, replacement
is scheduled for after the CLI exits; inspect the printed result-file path to
confirm completion. An update failure preserves or restores the previous
executable. Temporary Windows helper files can be removed after completion.

Final replacement is locked across cooperating updater processes and requires
the installed executable to match the running image that started the update.
An overlapping update or a changed installation is rejected; restart the CLI
before retrying. If the operating system cannot prove that image identity, the
update fails without replacement. Persistent self-update lock files must remain
in place. This guard does not coordinate external installers or privileged
filesystem changes. Source installations retain their Git update path.

`doctor --json` emits structured, redacted diagnostics and returns a failing
exit code when a check fails. A stopped server alone is not an error. Each
successful setup/update also records installation evidence under its datastore
directory in `.provenance/<server>.installation.json`. Unknown versions and checksums remain
unknown; the record does not imply a full lifecycle test passed.

If a command reports that server state is busy, another command holds its lock.
Wait for it to finish. Do not delete lock files while AlphaGSM is running. The
operating system releases locks when their owning process exits.

See [the developer release contract](../DEVELOPERS.md#standalone-release-contract)
for maintainer signing setup and CI requirements.
