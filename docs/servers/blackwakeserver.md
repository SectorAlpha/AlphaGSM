# Blackwake

The `blackwakeserver` module runs the Windows dedicated server through the
shared Wine/Proton Docker image on Linux. It also supports a locally prepared
installation with Wine and Xvfb.

## Requirements

- Docker for the validated Linux runtime path. The Wine runtime image starts
  Xvfb so Unity can create its batch-mode window on a headless machine.
- SteamCMD runtime libraries (`lib32gcc-s1`, `lib32stdc++6`)
- Python packages from `requirements.txt`
- For local non-Docker launches on Linux: Wine plus `xvfb-run`

## Quick Start

Create the server:

```bash
alphagsm myblackwak create blackwakeserver
```

Run setup:

```bash
alphagsm myblackwak setup
```

Start it:

```bash
alphagsm myblackwak start
```

Check it:

```bash
alphagsm myblackwak status
```

Stop it:

```bash
alphagsm myblackwak stop
```

## Setup Details

Setup configures:

- the game port (default 7777)
- the Steam query port (default 27015)
- the install directory
- SteamCMD downloads the server files

For a process runtime, prepare the upstream native configuration and companion files in an isolated environment before serving. Docker performs this initialization automatically.

## Useful Commands

```bash
alphagsm myblackwak update
alphagsm myblackwak backup
```

## Notes

- Module name: `blackwakeserver`
- Default game port: 7777
- Default query port: 27015
- Current validation status: PASSED 2026-05-30 on the Docker-backed
  `wine-proton` runtime. `query` and `info` use the stable generic `tcp`
  health surface on the managed main port for every runtime instead of
  embedding process-versus-Docker behavior in the game module. The shared
  Docker host-resolution correction is pending replacement CI.

<!-- alphagsm-server-variables:start -->

## Server variables

After `create blackwakeserver`, inspect or change these with `set`:

```bash
alphagsm myserver set --list
alphagsm myserver set KEY --describe
alphagsm myserver set KEY VALUE
```

This module does not declare schema-backed keys. `set --list` after
create is still the live source of truth.

<!-- alphagsm-server-variables:end -->

## Developer Notes

### Run File

- **Executable**: `BlackwakeServer.exe`
- **Location**: `<install_dir>/BlackwakeServer.exe`
- **Engine**: Unity
- **SteamCMD App ID**: `423410`

### Server Configuration

- **Config file**: `Server.cfg` in the install directory. On a fresh Docker installation AlphaGSM runs the installed executable privately to generate this file and its native companions. The initializer uses the selected image, read-only game assets, an isolated network and no published ports. AlphaGSM then applies its managed settings before Start. Existing operator configuration is preserved.
- **Max players**: `54`
- **Upstream flow**: the bundled `SERVER GUIDE.txt` says the first `BlackwakeServer.exe -batchmode -nographics` launch generates `Server.cfg` and exits, and that alternate configs can be selected with `-configFile <name>`.
- **Managed defaults**: AlphaGSM writes `serverName`, `port`, `sport`, and `gamemode` to `Server.cfg` before launch. The default game mode is `7`. The datastore setting `serverpassword` maps to the native `password` key. A configured password disables automatic bot crews with `useBots=0`.
- **Template**: See [server-templates/blackwakeserver/](../server-templates/blackwakeserver/) if available

### Maps and Mods

- **Map directory**: Check game documentation
- **Mod directory**: Check game documentation
- **Workshop support**: No
