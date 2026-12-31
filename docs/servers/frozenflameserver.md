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

### Isolated CI SDK trial

The investigation branch has a test-only trial enabled by both Linux GitHub Actions
and `ALPHAGSM_FROZENFLAME_SDK_TRIAL=managed-client`. After the normal smoke setup,
it atomically copies the managed SteamCMD `linux64/steamclient.so` over only
`FrozenFlame/Binaries/Linux/steamclient.so` inside the fresh temporary install.
The original, its mode and bounded SHA-256 metadata remain beside it for verified
rollback during smoke cleanup. Links, escaping installation paths, changed files
and oversized inputs are refused. Shared SDKs, HOME, UserDir, worlds and config are
untouched, and the earlier ineffective library-search launch hook is removed.

The trial captures the same bounded mappings, socket ownership and direct A2S
evidence on readiness success or failure. Neither TCP connectivity nor an SDK
string marker proves engine readiness. The marker is bounded string-presence
evidence, not proof an interface can be instantiated. This trial is confined to
the disposable CI install and is not a production repair or an operator command.

The direct-query observation records only canonical request classification/length,
response framing classification/length, and which response stage timed out. It
forwards the existing A2S exchange and challenge handling unchanged; no challenge
token or datagram payload is published. Child-owned query sockets are sampled
before and after for IPv4/IPv6 family, any/loopback/other bind category, queue byte
counts and drops. Queue snapshots are not packet totals and do not prove a game
consumed a request. When an owned query socket has no observed IPv4 bind compatible
with loopback, the diagnostic records that fact and skips the localhost probe;
it does not guess or query a different address. Readiness and its deadline remain
unchanged.

After the smoke readiness check has failed, its diagnostic invocation opts into
`--passive-game-greeting`. It rechecks the native executable, configured game port,
network namespace and owned IPv4 listener before opening one localhost connection.
It sends no application bytes and shares a two-second deadline across connection
and receive, capped at 4096 bytes. Output contains only byte count, framing/type
and narrowly allowlisted plain-JSON game metadata; unknown payloads and errors are
not echoed. No request or length-prefix protocol is assumed. No greeting means
only that no passive greeting arrived; any response remains diagnostic evidence.
The smoke result stays failed regardless of this diagnostic's outcome.

The same failure branch opts into `--native-profile`: two read-only procfs samples
one second apart, with executable, user and process start-time revalidation. It
reports numeric CPU and main-thread context-switch deltas, approximate memory,
and at most 64 threads reduced to fixed role, state and wait categories. Original
thread names, paths and raw records are omitted. LLDB availability is recorded,
but no debugger is executed or attached and no process is signalled. Activity or
inactivity is diagnostic evidence, not a readiness criterion.
