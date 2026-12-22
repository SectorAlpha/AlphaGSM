# Standards and reused components

## What is implemented

| Area | Existing component or specification | AlphaGSM-specific responsibility |
| --- | --- | --- |
| Container execution | Docker and OCI-compatible runtime behavior | Stable server-resource identity and approved lifecycle profiles |
| OS isolation | Unix permissions, process groups, Docker namespaces/cgroups | Selecting and verifying a QA isolation profile |
| Transport data | JSON and published JSON Schema Draft 2020-12 contracts | The version-1 control envelope, operations and errors |
| Remote transport | OpenSSH, pinned host keys and noninteractive stdin | Selecting a saved node and preventing administrator fallback |
| Desktop credentials | `keyring` and OS credential stores | Profile metadata, import flow and response redaction |
| Native Windows cleanup | OS Job Objects via Microsoft's `windows-sys` bindings | Owning helper trees before execution and bounded cancellation |
| Persistent policy | Python's SQLite transactions | Resource registration, grant attenuation, expiry, revocation and job admission |
| Contract validation | The established `jsonschema` library in CI | Protocol examples and negative contract cases |

The request, profile and response schemas live in
[`src/core/control/schemas`](../src/core/control/schemas). Schemas describe data
shape; authorization, ancestry, current identity, deadlines and runtime checks
remain the broker's responsibility. Passing schema validation does not confer
permission to perform an operation.

Python standard-library primitives generate credentials, store only their digest
and compare it using the standard constant-time comparison API. AlphaGSM adds no
new cryptographic algorithm or self-designed token signature scheme.

## What is not a standard-compliance claim

The wire envelope is an AlphaGSM protocol, not JSON-RPC 2.0, HTTP/OpenAPI, UCAN or
an OCI-defined delegation mechanism. Linux process capabilities and the right to
restart one registered game server belong to different permission layers.
Applications communicate through the documented enforcing broker rather than
passing kernel capabilities between arbitrary Docker containers.

The [JSON-RPC 2.0 specification](https://www.jsonrpc.org/specification) is a useful
future transport option. A compliant adapter needs IDs, standard errors,
notifications and batch semantics as well as an explicit authenticated binding;
renaming a few envelope fields would not establish conformance. Such an adapter
must preserve the same policy and must not introduce a second administrator path.

The [seL4 tutorial](https://docs.sel4.systems/Tutorials/capabilities.html) informed
the resource-specific, narrower-authority and revocation design. This broker is
an application service with a trusted OS owner. It does not run on seL4 and is
not formally verified. Reusing a mature library does not by itself formally
verify the surrounding grant policy or sandbox.

## QA provider reuse

The approved QA scope includes a disposable Linux VM, a restricted container CLI
lane, and an optional Windows Sandbox client profile. Current implementation
and unavailable live acceptance lanes are described in [the QA roadmap](qa-sandbox-roadmap.md).

Use established providers rather than implementing a hypervisor or container
runtime: libvirt/QEMU KVM domain UUIDs and cloud-init for the executable VM adapter,
Docker controls for the container lane, and Microsoft's documented `.wsb` format
for Windows Sandbox. Multipass is retained as a planning-only adapter until an
independent immutable provider identity observer is available. Their installed versions and effective capabilities must be
recorded; missing resource enforcement must fail the required preflight.

GitHub documents that nested virtualization is not officially supported on
standard hosted runners. VM and Windows Sandbox acceptance therefore needs a
suitably provisioned test runner, with missing virtualization reported explicitly.
Native Windows process tests on a hosted runner do not establish Windows Sandbox
or a complete game-install UX has been tested.

Primary references: [OCI Linux configuration](https://github.com/opencontainers/runtime-spec/blob/main/config-linux.md),
[JSON Schema Draft 2020-12](https://json-schema.org/draft/2020-12),
[Microsoft Rust bindings](https://github.com/microsoft/windows-rs),
[libvirt domain XML](https://libvirt.org/formatdomain.html),
[libvirt storage XML](https://libvirt.org/formatstorage.html),
[cloud-init NoCloud](https://docs.cloud-init.io/en/latest/reference/datasources/nocloud.html),
[Multipass](https://canonical.com/multipass/docs/latest/),
[Windows Sandbox configuration](https://learn.microsoft.com/en-us/windows/security/application-security/application-isolation/windows-sandbox/windows-sandbox-configure-using-wsb-file),
[GitHub hosted-runner limitations](https://docs.github.com/en/actions/concepts/runners/github-hosted-runners).
## Docker and OCI boundaries

[OCI Image](https://github.com/opencontainers/image-spec),
[OCI Runtime](https://github.com/opencontainers/runtime-spec) and
[OCI Distribution](https://github.com/opencontainers/distribution-spec) specify
image content, runtime configuration and registry distribution. They do not
specify a right to restart one sibling container or an application delegation
protocol. Docker's [Engine API](https://docs.docker.com/reference/api/engine/)
and [authorization plugin interface](https://docs.docker.com/engine/extend/plugins_authorization/)
are established administrative primitives. AlphaGSM's broker is the enforcing
application layer above those primitives; the client never receives Engine API
or raw socket authority. Only the trusted broker owns Docker authority.

A digest pins content; it does not authenticate a publisher. The QA verifier uses
the maintained [GitHub CLI attestation verifier](https://cli.github.com/manual/gh_attestation_verify)
with an exact SectorAlpha/AlphaGSM repository and publisher workflow, the GitHub
OIDC issuer, source ref and source commit, and denial of self-hosted signers.
The policy accepts only digest-pinned SectorAlpha runtime/manager image names.
Required missing, invalid or unavailable proof blocks candidate launch.
Local CI builds are reported as `local-build`, without a signed-publisher claim.

The GitHub verifier's OCI mode currently documents registry authentication as a
prerequisite. The application does not prompt ordinary testers for GitHub login
or silently trust an image when anonymous verification is unavailable. Tool
bundling and anonymous public-registry verification remain explicit distribution
acceptance items; unavailable proof fails closed. Verifier output and credentials
are not copied into QA reports.


The libvirt lane uses existing fully allocated block storage, pool/volume keys,
immutable LVM UUIDs and Linux cgroup evidence. It adds no hypervisor or storage
format. The no-NIC guest uses the standard QEMU guest agent for approved input
transfer; candidate data never selects a host mount, hypervisor URI or XML.
Authenticode verification and an independently pinned publisher certificate gate
native Windows installer launch. Launching the client is not CPU/disk/lease or
GUI acceptance evidence; those controls remain requested/unknown in its report.
