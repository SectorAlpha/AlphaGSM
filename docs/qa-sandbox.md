# Try AlphaGSM in a disposable QA environment

Use a test computer or an explicitly disposable GitHub runner. Keep your normal
servers, personal home folder, Docker socket and account credentials outside the
candidate environment. The CLI route works without installing Desktop.

## Choose a lane

- **Linux VM** is the intended full Minecraft install/start/connect route. The
  adapter prepares a Multipass launch plan and checks observed limits, but live
  acceptance needs an owner-provisioned runner and an independent immutable
  instance-identity observer. It currently reports unavailable before install.
- **Restricted Docker CLI** runs a locally built or publisher-verified image with
  no host socket, one pinned static observer file mounted read-only, no network, a read-only root and bounded private
  scratch under `/home/qa`. It shares the host kernel. A Minecraft download needs
  the VM lane; the offline CLI lane is not a game-install acceptance claim.
- **Windows Sandbox** generates a native `.wsb` profile for client onboarding.
  `alphagsm qa windows-capabilities` checks edition, feature and virtualization
on Windows. Actual GUI acceptance requires a supported Windows edition, enabled Sandbox
  feature, virtualization, matching installer architecture and a dedicated runner
  or tester session. It is separate from Linux server validation.

## CLI commands

`alphagsm qa capabilities` lists the adapters. `alphagsm qa preflight PROFILE.json`
creates a disposable observation-only container and prints JSON Lines describing
requested, enforced, unsupported or unknown controls, then cleans it. It uses a
separate run ID and executes no candidate CLI command.
`alphagsm qa run PROFILE.json` starts only after all mandatory controls are proven.
`alphagsm qa list`, `alphagsm qa report RUN_ID`, `alphagsm qa cleanup RUN_ID` and
`alphagsm qa reap` inspect evidence and remove only recorded, owned full container
IDs. The reaper queries expired live runs directly in pages; retained cleaned
history cannot hide them. The private registry keeps at most 1,000 cleaned runs
and their reports, independently of live records. There is no global Docker prune or Multipass purge.

The trusted outer runner supplies `--observer` and `--observer-sha256` (or the
corresponding `ALPHAGSM_QA_OBSERVER` / `ALPHAGSM_QA_OBSERVER_SHA256` settings).
That static BusyBox artifact must come from the trusted runner distribution or
its independent `qa/observer` build, never from the candidate image or candidate
manifest. Preflight pins its bytes, rejects a dynamic ELF loader, mounts only
that file read-only, and disables image health checks. Missing trusted observer
input fails closed. Normal testers use an owner-prepared runner; this is not a
request to install host tooling.

The profile schema is in `src/core/qa/schemas/manifest.v1.schema.json`. Reviewed
examples live in `qa/`. An image content digest is not publisher verification:
released images require the exact publisher attestation policy; a CI-built image
uses an explicit `local-build` status. Missing verification tooling, proof or
mandatory limits stops the run. The application never asks a tester to enter a
GitHub token as a workaround.

## Minecraft tester flow in the Linux VM

This is the acceptance script for a prepared VM lane, **not a completed live
acceptance result**. An owner prepares the provider and approved AlphaGSM artifact;
a novice tester should not need developer tools or host software installation.

1. Open the disposable Linux QA session. Its home is `/home/qa`; use the normal
   AlphaGSM library there, rather than a temporary host directory.
2. Create `qa-minecraft` with the `minecraft.vanilla` module. Choose its default
   installation folder in the QA home. Review Mojang's EULA when prompted.
3. Run setup, then start. Wait for AlphaGSM readiness and inspect status/query
   results. The report must distinguish installation success from readiness.
4. Connect Minecraft Java Edition to the QA node and the game port displayed by
   AlphaGSM. Record whether the connection worked and how long onboarding took.
5. Open logs, stop the server and confirm the process stopped. Export the bounded
   redacted QA report, then close the disposable session.

Record failed downloads, disk-full or missing prerequisites as failures. A stopped
or expired run must revoke temporary grants and clean up its owned resources.
The independent broker tests also prove that server A access cannot control server
B, narrower grants cannot widen authority, and revoked log streams close promptly.

## Windows native client flow

Put **only** the approved signed installer in a dedicated input folder. Do not
share your Downloads folder, user profile, SSH directory or a folder containing
credentials. Generate the profile:

```powershell
alphagsm qa wsb --input 'C:\AlphaGSM-QA-Input' --memory 4096 > AlphaGSM-QA.wsb
```

Double-click the `.wsb` file on a supported Windows Pro, Enterprise or Education
computer with Sandbox already enabled. Inside Sandbox, open `C:\QA-Input`, run
the installer, start AlphaGSM Desktop and verify first-run onboarding. The input
folder is read-only. Clipboard, camera, microphone, printers and vGPU are disabled.
The default generated profile has networking disabled.

A remote-node GUI check requires an explicitly selected network-enabled profile
(`--network`) and an outer test network restricted to the disposable QA node.
Windows Sandbox's network toggle cannot allow only one destination. Import a
short-lived restricted node profile inside the guest, verify available servers,
try an allowed status operation and an out-of-grant operation, then close Sandbox
and revoke the profile. Do not embed credentials in the `.wsb` file.

`MemoryInMB` is not a CPU or disk quota. Required CPU/disk/network-destination
restrictions without an outer enforcing boundary make this lane unsupported.
Wine/Proton checks exercise compatibility; they do not prove Windows Sandbox
isolation or native GUI acceptance. An unavailable dedicated runner is reported
as unavailable, never as a passing Sandbox test.
