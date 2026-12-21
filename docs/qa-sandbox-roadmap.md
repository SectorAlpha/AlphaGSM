# QA sandbox delivery plan

The approved scope includes all three lanes: a disposable Linux VM, container-only
CLI smoke testing, and a Windows Sandbox client profile. The delegated broker, strict manifest/report contracts, offline container CLI
adapter with observed cgroups and owned cleanup, image-proof policy, Multipass
planning/limit adapter, and Windows Sandbox XML generator are implemented.
Full VM provisioning/Minecraft acceptance and native Sandbox GUI acceptance
remain unavailable pending independent provider identity and configured runners.
See [the tester guide](qa-sandbox.md) for exact runnable boundaries.

## 1. Shared manifest, preflight and evidence

Define a JSON Schema Draft 2020-12 manifest for provider, approved test artifact,
checksum, selected game, CPU/RAM/disk/process/log limits, network policy, lease and
artifact retention. Emit JSON Lines events with a versioned schema, run/resource
IDs, timestamps, decisions and reasons. Report each boundary as declared,
verified, denied, unsupported or unknown. The trusted outer observer supplies
provider evidence; experimental code cannot certify its own isolation.

Preflight checks provider availability, virtualization, capacity with a host
reserve, guest architecture, artifact identity and enforceable limits. Do not
install host software or silently weaken an isolation profile. Missing mandatory
controls produce a structured terminal failure before game installation.

## 2. Disposable Linux VM

Implement the first adapter with Canonical Multipass and cloud-init. Pin the
Ubuntu image identity and approved core binary/source artifact; verify checksums
before transferring them. Use structured provider arguments, no broad host mounts
or production credentials, and a private Docker daemon inside the guest.

A trusted outer supervisor maintains an exclusive per-run record, lease deadline
and owned cleanup. CPU/RAM/disk enforcement belongs to the provider and must be
observed, not inferred from requested flags. Record provider version/instance
identity. On timeout or interruption, delete only that recorded VM; never issue a
global provider purge. Export bounded redacted evidence through a narrow transfer
channel before cleanup. An independent reaper handles abandoned expired records.

Start with the proposed small profile of 4 vCPUs, 8 GiB RAM, an 80 GiB guest disk,
a 60-minute lease and 256 MiB logs. Benchmark and retain a host reserve. Steam-heavy
games need separately selected larger profiles.

## 3. Container-only CLI lane

Use rootless Docker where supported. Run the CLI without a host Docker socket,
privilege escalation, host PID/network namespace, broad bind mounts or personal
home directory. A source/binary input is read-only; scratch data and outputs are
private, bounded and disposable. Drop unnecessary process capabilities, retain
runtime seccomp/LSM restrictions and verify effective cgroup limits.

This lane verifies CLI behavior and delegated client permissions. It shares the
host kernel and is not presented as the same containment boundary as the VM.
Owner/broker and game-lifecycle tests requiring Docker authority run inside the
VM, or an explicitly disposable GitHub runner environment.

## 4. Windows Sandbox client

Generate Microsoft's `.wsb` configuration with a read-only installer input,
restricted redirection and explicit network settings. Launch the signed native
Desktop installer or CLI artifact and record its version. The remote-node profile
uses a short-lived restricted SSH identity to the disposable Linux VM.

Check Windows edition, optional-feature availability, virtualization and native
architecture. Report unsupported systems with an alternative VM route. Windows
Sandbox networking is an enable/disable switch, not a per-destination firewall;
strict QA-node-only connectivity needs an outer controlled network boundary.
Do not claim `.wsb` memory configuration also enforces disk or CPU quotas.

## 5. Real tester scenario and CI

A tester follows a concise Minecraft flow: create the sandbox, install the approved
server into its default library, start it, confirm readiness and connect, inspect
logs, stop it, and export a redacted report. Desktop is optional for the CLI lane;
the Windows lane separately verifies native installation and onboarding.

Contract and policy tests run on GitHub-hosted runners. Real VM and Windows
Sandbox acceptance uses a dedicated, appropriately provisioned GitHub runner;
standard hosted nested virtualization is not guaranteed. Never expose a trusted
self-hosted runner directly to arbitrary fork code: the trusted runner starts a
disposable guest, and only that guest receives the candidate artifact.

Acceptance covers narrow grants, unrelated-resource denial, revocation during
logs, resource-limit fixtures, failed install, disk-full behavior, interrupted
cleanup, expired leases and artifact privacy. Record failed or unsupported lanes
explicitly. A skipped virtualization run is not passing sandbox evidence.

See [the security design](qa-sandbox-design.md) and
[standards/reused components](control-standards.md) for boundaries and references.
