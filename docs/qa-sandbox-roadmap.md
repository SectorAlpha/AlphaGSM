# QA sandbox delivery plan

The approved scope includes all three lanes: a disposable Linux VM, restricted
container CLI smoke testing, and a Windows Sandbox client profile. Implemented
code includes manifests/reports, observed Docker limits and owned cleanup, image
proof policy, a UUID-backed libvirt VM adapter with cloud-init and guest-agent
transfer, an executable Minecraft tester, and signed-input Windows launch.
Multipass remains a planning-only seam without an immutable identity observer.

Actual Docker acceptance runs in GitHub. Full KVM VM/Minecraft and native Sandbox
GUI acceptance remain external: they need owner-provisioned capable runners.
Implemented operations and unit contracts do not establish those live results.
See [the tester guide](qa-sandbox.md) and [VM runner setup](../qa/libvirt/README.md).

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

The executable adapter uses established libvirt/QEMU KVM domain UUIDs and
cloud-init NoCloud. The trusted outer owner selects a read-only approved Ubuntu
raw base image and a dedicated logical LVM pool outside candidate input. No
hypervisor, host package, pool or production node is installed/configured by the
adapter. Multipass launch is denied until an independent immutable provider
identity observer exists; a reusable name or guest machine-id is insufficient.

Create fresh fully allocated raw block volumes, verify their pool keys and
immutable LVM UUIDs, reject thin/sparse/directory storage, and record ownership
before mutation. Cleanup targets only recorded domain UUIDs and those volume
identities/nonces. There is no global pool purge or remove-all-storage operation.
The outer supervisor observes actual QEMU CPU/RAM cgroups and block capacity
before candidate transfer. Unknown mandatory enforcement denies installation.

The first executable profile has no NIC and no host filesystem shares. Approved
core and Minecraft JAR bytes transfer through the QEMU guest agent after checks
pass. The trusted root tester runs candidate commands as unprivileged `qa`,
exercises the normal default folder under `/home/qa`, verifies the actual
Minecraft status protocol and stop, and exports bounded allowlisted step evidence.
Raw candidate output is counted against a guest budget, not exported blindly.

The 4 CPU/8 GiB/80 GiB/60-minute starting profile remains subject to benchmarking.
RAM includes a 512 MiB VMM reserve and disk includes a 4 MiB seed. One live VM per
private registry and host/pool headroom prevent default QA overcommit. Guest
process counts remain unknown; requiring them denies this profile. Multiplayer
or Desktop connectivity requires a separately enforced QA network profile and
is not proven by the no-NIC lifecycle. Real KVM acceptance needs a configured
dedicated runner; standard hosted nested virtualization is not officially supported.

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
