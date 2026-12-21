# Deathmatch Classic

This guide covers the `dmcserver` module in AlphaGSM.

`dmcserver` is currently `PASSED` on the documented Ubuntu 24.04 Linux baseline. The current GitHub integration lane still exercises both process and Docker runtime selection, and the validated Linux lifecycle stays aligned across both backends while local runs remain process-backed by default unless you opt into the Docker backend.

## Requirements

- `screen`
- SteamCMD runtime libraries (`lib32gcc-s1`, `lib32stdc++6`)
- Python packages from `requirements.txt`

## Quick Start

Create the server:

```bash
alphagsm mydmcserve create dmcserver
```

Run setup:

```bash
alphagsm mydmcserve setup
```

Start it:

```bash
alphagsm mydmcserve start
```

Check it:

```bash
alphagsm mydmcserve status
```

Stop it:

```bash
alphagsm mydmcserve stop
```

## Setup Details

Setup configures:

- the game port (default 27015)
- the install directory
- the executable name
- SteamCMD downloads the server files
- default configuration and backup settings

SteamCMD can interrupt a partially downloaded HLDS installation. AlphaGSM resumes recognized partial-download failures with bounded retries, keeping the chosen game and folder. Setup still fails if SteamCMD does not confirm installation success.

## Useful Commands

```bash
alphagsm mydmcserve update
alphagsm mydmcserve backup
```

## Notes

- Module name: `dmcserver`
- Default port: 27015

<!-- alphagsm-server-variables:start -->

## Server variables

After `create dmcserver`, inspect or change these with `set`:

```bash
alphagsm myserver set --list
alphagsm myserver set KEY --describe
alphagsm myserver set KEY VALUE
```

| Key | Aliases | Type | What it does |
| --- | --- | --- | --- |
| `map` | gamemap, startmap, level, worldname | string | The currently selected map or level. Example: `dcdm5`. |
| `maxplayers` | users | integer | Maximum number of player slots. Example: `16`. |
| `port` | gameport | integer | The primary game port. Example: `27015`. |
| `rconpassword` | rconpass, querypassword, query_administrator_password | string | Remote console password for administrative access. Stored as a secret. |
| `servername` | hostname, name | string | The server's public name shown to players. Example: `AlphaGSM Deathmatch Classic`. |
| `serverpassword` | sv_password, password | string | Password required for players to join the server. Stored as a secret. |

<!-- alphagsm-server-variables:end -->

## Developer Notes

### Run File

- **Executable**: `hlds_run`
- **Location**: `<install_dir>/hlds_run`
- **Engine**: GoldSrc (HLDS)
- **SteamCMD App ID**: `90`
- **Mod App ID**: `dmc`

### Server Configuration

- **Config file**: `dmc/server.cfg`
- **Key settings**:
  - `hostname` — Server name
  - `sv_maxrate` — Max network rate
  - `rcon_password` — Remote console password
- **Default port**: `27015`
- **Default map**: `dcdm5`
- **Max players**: `16`
- **Ports**:
  - Game port: `27015` (UDP)
  - Client port: `27005` (UDP)
- **Template**: See [server-templates/dmcserver/](../server-templates/dmcserver/)

### Maps and Mods

- **Map directory**: `dmc/maps/`
- **Mod directory**: `dmc/dlls/`
- **Workshop support**: No
- **Map install**: Copy `.bsp` files into `dmc/maps/` and add to `dmc/mapcycle.txt`.
- **Mod install**: Use Metamod in `dmc/dlls/` or AMX Mod X in `dmc/addons/amxmodx/`.
