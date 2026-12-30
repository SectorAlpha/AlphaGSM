# Frozen Flame

This guide covers the `frozenflameserver` module in AlphaGSM.

`frozenflameserver` is currently `PASSED` on the documented Ubuntu 24.04 Linux baseline. The GitHub integration lane exercises process and Docker runtimes. Validation of the Docker host-user change is pending CI; local runs use the process runtime unless you select Docker.

## Requirements

For Docker, run AlphaGSM as a normal user with Docker access. The server rejects root; its container uses your user and group IDs and a private writable home directory.

- `screen`
- SteamCMD runtime libraries (`lib32gcc-s1`, `lib32stdc++6`)
- Python packages from `requirements.txt`

## Quick Start

Create the server:

```bash
alphagsm myfrozenfl create frozenflameserver
```

Run setup:

```bash
alphagsm myfrozenfl setup
```

Start it:

```bash
alphagsm myfrozenfl start
```

Check it:

```bash
alphagsm myfrozenfl status
```

Stop it:

```bash
alphagsm myfrozenfl stop
```

## Setup Details

Setup configures:

- the game port (default 27015)
- the install directory
- SteamCMD downloads the server files

## Useful Commands

```bash
alphagsm myfrozenfl update
alphagsm myfrozenfl backup
```

## Notes

- Module name: `frozenflameserver`
- Default port: 27015

<!-- alphagsm-server-variables:start -->

## Server variables

After `create frozenflameserver`, inspect or change these with `set`:

```bash
alphagsm myserver set --list
alphagsm myserver set KEY --describe
alphagsm myserver set KEY VALUE
```

| Key | Aliases | Type | What it does |
| --- | --- | --- | --- |
| `dir` | — | string | Install directory for the server. |
| `exe_name` | — | string | Server executable filename. |
| `port` | gameport | integer | The game port for the server. Example: `7777`. |
| `queryport` | — | integer | The query port for the server. Example: `27015`. |

<!-- alphagsm-server-variables:end -->

## Developer Notes

### Run File

- **Executable**: `FrozenFlameServer.sh`
- **Location**: `<install_dir>/FrozenFlameServer.sh`
- **Engine**: Custom (SteamCMD)
- **SteamCMD App ID**: `1348640`

### Server Configuration

- **Config file**: See game module source
- **Template**: See [server-templates/frozenflameserver/](../server-templates/frozenflameserver/) if available

### Maps and Mods

- **Map directory**: Check game documentation
- **Mod directory**: Check game documentation
- **Workshop support**: No

### Console logging experiment

The launcher includes `-stdout -FullStdOutLogOutput` alongside `-log`, following
[Epic's logging guidance](https://dev.epicgames.com/documentation/en-us/unreal-engine/unreal-engine-pixel-streaming-reference).
This candidate still needs Frozen Flame lifecycle validation in CI. A screen
session or a TCP fallback response alone does not establish engine readiness.

Failure diagnostics compare forwarded logging switches and numeric ports, child-owned
socket inodes, a direct Steam A2S response, and mapped/bundled SDK library identities.
The SDK comparison follows the [vendor Docker launcher](https://github.com/misterialgames/FrozenFlameServer/blob/main/docker/start.sh),
which links its bundled `steamclient.so` into the user's `sdk64` directory.
The [vendor port guide](https://github.com/misterialgames/FrozenFlameServer/blob/main/docs/SETTINGS.md#ports)
identifies separate game UDP, saved-server-status TCP and Steam-query UDP ports;
it does not document the TCP status request/response format. User-home log locations
are tightly scoped Unreal candidates, not evidence that this build writes there.

The isolated SDK-selection trial uses the existing process launch hook to prepend
the managed SteamCMD `linux64` directory to this Linux game's library search path.
It keeps the selected executable and working directory, appends the inherited
library path, and leaves HOME, UserDir, worlds, bundled files and the shared SDK
untouched. Docker still receives the original command. This remains an experiment:
only changed library mappings plus valid native query evidence can support a fix.
The diagnostic client marker is a bounded string-presence observation, not proof
that an interface can be instantiated.
