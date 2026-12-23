# Capability-oriented QA sandbox proposal

Status: scope approved for all three QA lanes; implementation boundaries are in
[the delivery roadmap](qa-sandbox-roadmap.md). Offline container runs and reports
are implemented; libvirt/QEMU VM provisioning, transfer and the Minecraft tester
are executable code with unit contracts. Live VM/Minecraft and native Windows GUI
acceptance remain unverified without dedicated capable runners. The delegated broker and its container acceptance tests
are implemented separately. This proposal covers CLI-first testing, with an
optional Desktop client and native Windows client testing.

## Security model

The [seL4 capability tutorial](https://docs.sel4.systems/Tutorials/capabilities.html)
is a useful design reference: authority identifies a particular object and its
permitted operations, and derived authority can be revoked. Apply that to stable
server resource IDs, independently authenticated recipients, explicit delegation,
monotonically narrower rights, complete ancestor validation and cascading
revocation. Removing a saved client profile is distinct from revoking authority.
The current broker uses an application-level credential and grant registry; it
has neither seL4's kernel enforcement nor a formal verification claim.

[OCI Linux configuration](https://github.com/opencontainers/runtime-spec/blob/main/config-linux.md)
describes namespaces, cgroups and kernel restrictions. Those controls should
limit each test workload, while the broker separately controls which registered
servers it may operate. OCI process privileges do not themselves express an
application-level right to restart a particular sibling container.

A QA environment must also contain bugs in the owner broker, game modules and
installer code. Mounting a production host Docker socket into experimental code
would put those components inside the production trust boundary.

## Options

| Approach | Intended use | Boundary and trade-off |
| --- | --- | --- |
| Disposable Linux VM with a private Docker daemon — recommended | Branch binaries, real installs, game lifecycle and broker tests | Independent guest kernel and disk; requires a VM provider and some startup cost |
| Rootless container lane | Fast CLI smoke tests with minimal setup | Shares the host kernel; useful additional coverage, with no production Docker socket or broad bind mounts |
| Windows Sandbox client plus disposable Linux node | Native Windows client onboarding and remote-server UX | Requires a supported Windows edition and virtualization; complements the Linux server lane |

[Docker rootless mode](https://docs.docker.com/engine/security/rootless/) reduces
host privilege. Its resource controls depend on host cgroup/systemd support;
missing enforcement must be reported rather than treated as successful isolation.

[Windows Sandbox](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/)
provides a disposable environment with a separate kernel on supported editions.
The proposed client profile uses read-only application input, no broad writable
host shares, disabled clipboard/device redirection where supported, and explicit
network configuration for the QA node. Windows Home needs an alternative VM.
The CLI-only lane remains usable without a Desktop installation.

## Recommended first delivery

1. The libvirt/QEMU adapter launches a fresh UUID-identified Linux VM from an
   independently approved read-only base, with fixed block disks. Its first
   process-runtime Minecraft profile has no NIC; broker cases may use an owner-
   prepared private Docker daemon inside a separate VM profile. The experimental broker and all test game
   containers live inside that VM. No host Docker socket, personal home directory,
   production credentials or production game data enter the guest.
2. Start with a reviewed Minecraft profile and a small synthetic service. A tester
   can run a single CLI lifecycle scenario and optionally connect Desktop using
   an expiring restricted SSH profile. Multiplayer ingress is explicitly scoped
   to the selected QA ports; administration remains private.
3. A proposed small profile has 4 vCPUs, 8 GiB RAM, an 80 GiB bounded guest disk,
   a 60-minute lease and a 256 MiB log budget. These are starting values to
   benchmark, not universal game requirements. Larger profiles require deliberate
   selection; Steam-heavy servers may need substantially more disk and memory.
   The host checks available capacity and keeps a reserve before allocation.
4. The outer supervisor enforces VM limits, lease expiry and disk allocation.
   Container cgroup limits and a non-root tester account add inner restrictions.
   Unsupported or unverified required limits fail preflight before installation.
5. Export redacted evidence through a narrow artifact channel, then destroy the
   guest and ephemeral grants. Interrupted runs remain discoverable for cleanup.
   A per-run ownership record prevents cleanup from touching unrelated resources.

Provider choice, network exposure and deploying a runner onto shared
infrastructure require a separate concrete implementation design. Existing
production nodes must not be used implicitly as disposable test machines.

## Structured access and evidence report

Use JSON Lines with a published, versioned AlphaGSM schema. This is an AlphaGSM
contract, not a claim that OCI defines a cross-container delegation protocol.
Human-readable summaries can render the same events.

Each event includes schema version, run ID, timestamp, component, event type,
resource alias, operation, decision/reason and enforcement evidence. Never include
credentials, environment values, personal host paths or unrestricted raw inspect
output. Representative event shapes are:

```json
{"schemaVersion":1,"runId":"qa-example","event":"access.check","operation":"server.restart","resource":"server-a","decision":"allowed","evidence":"broker-authorized"}
{"schemaVersion":1,"runId":"qa-example","event":"access.check","operation":"server.stop","resource":"server-b","decision":"denied","reason":"outside-grant"}
{"schemaVersion":1,"runId":"qa-example","event":"isolation.check","control":"memory-limit","requestedMiB":8192,"observedMiB":8192,"verification":"verified"}
{"schemaVersion":1,"runId":"qa-example","event":"isolation.check","control":"disk-quota","verification":"unknown","reason":"provider-evidence-unavailable"}
```

Distinguish policy declarations, observed enforcement and unknown states. Report
only the permissions and boundaries actually checked; a program's self-report
cannot prove the absence of all possible host access. An outer trusted observer
supplies the VM, network and quota evidence independently of experimental code.

## Acceptance criteria

- CLI alone can provision the approved QA game inside the guest, start it, query
  readiness, export logs and stop it. Desktop is an optional consumer.
- A real Windows native client can connect to the disposable Linux node; a
  Windows Sandbox manual lane verifies installation and first-run usability.
  Hosted CI reports virtualization limitations explicitly and does not claim a
  skipped VM/Sandbox test passed.
- Tests exercise grant A versus B, narrower delegation, revocation during logs,
  denied owner/Docker access, read-only canaries and restricted network access.
- Bounded fixtures verify CPU, RAM, process, disk, log and wall-time enforcement;
  they do not probe or mutate production resources.
- A failed install, missing virtualization, blocked dependency, full quota or
  interrupted session produces a structured terminal result and owned cleanup.
- A fresh tester can follow the Minecraft flow without manually installing
  development tooling. Record completion time and usability observations.

Implementation should be split into report/preflight, one VM provider and lease
cleanup, game lifecycle evidence, and optional Windows Sandbox/Desktop onboarding.
GitHub Actions runs tests; local test execution remains opt-in to the user's
chosen workflow rather than an assumption of this repository change.
