# Delegated container control

Give applications, containers and development tools limited game-server access
without sharing the Docker socket. AlphaGSM Desktop can import the same access
profile. This node-local protocol does not require a Sector Alpha account.

The node service currently runs on Linux. Windows and macOS Desktop clients can
use a saved SSH connection to a Linux node. This feature does not provision
Windows Sandbox, virtual machines, Wine or a remote hosted account service.

## How access is isolated

```mermaid
flowchart LR
  T["Client<br/>Desktop, CLI or a container"] -->|"SSH: pinned host key,<br/>forced command"| B["Node broker<br/>privileged: holds Docker access"]
  B -->|"exact container ID"| D["Docker daemon"]
  D --> A["Server A<br/>granted"]
  B -.->|refused| X["Server B<br/>not granted"]
  G["Grant<br/>resources + actions + expiry"] --- B
  classDef privileged stroke-width:3px
  classDef denied stroke-dasharray: 5 5
  class B privileged
  class X denied
```

Clients never receive the Docker socket or a shell. The broker is the only
component that talks to Docker, so it is the boundary that matters: it checks
each request against the client's grant, checks again when a queued job
starts, and audits every decision. Re-delegation can only narrow a grant, and
expiry or revocation of a parent ends every grant beneath it. A local client
uses the Unix socket directly instead of SSH. For how releases and runtime
images are signed and checked, see the release chain of trust.

## Permissions and resources

A grant selects resource IDs, actions and an expiry. The available actions are
`status`, `logs`, `start`, `stop` and `restart`. There is no arbitrary shell,
Docker command, deletion, image selection, provisioning or file access.

Sharing is off by default. An explicitly permitted recipient can issue child
grants to existing client identities, limited to a subset of its own resources
and actions, an equal or earlier expiry, and a smaller depth budget. The issuer
must be the parent's recipient. At most four links are allowed. Expiry or
revocation of any ancestor invalidates descendants. Root grants last at most
30 days. Sharing a credential is not delegation.

- **Adopted containers** retain the exact existing 64-character Docker ID and
  configuration on start, stop and restart. Automatic-removal containers cannot
  be adopted. A replacement with the same name is not accepted automatically.
- **Managed servers** retain their logical resource and persistent game files
  while the ordinary AlphaGSM runtime can be removed and recreated. Initially,
  only the audited built-in Mumble module supports delegated managed lifecycle.
  Other modules may operate dependency containers in their hooks; extending the
  allowlist requires reviewing those dependencies. Their persistent existing
  containers can still use adopted control.

Configuration or identity drift blocks operations until owner review. Images
must already be installed; delegated lifecycle cannot build or pull them.

## Run the node broker

Run as the same user, with the same AlphaGSM configuration, that owns the servers:

```sh
alphagsm control capabilities
alphagsm control serve
```

State defaults to `$XDG_STATE_HOME/alphagsm/control`, or
`$HOME/.local/state/alphagsm/control`. Override with
`control serve --state /absolute/private/directory`. Unix socket paths must fit
the operating system's socket-path length limit.

The state directory contains an administrative `owner.sock` and a dedicated
`clients/control.sock`. State directories are 0700; SQLite files and sockets are
0600, and the broker refuses to start if either directory allows group or other
access. Only the owner's own Unix user can connect to either socket, so a separate
account cannot be given access to the client socket. Reach it in one of two ways:
a container that runs as the owner's UID with only the **clients directory**
mounted, or the forced-command SSH key described under SSH and recovery. A
read-only bind mount still permits Unix socket connections. The owner socket stays
out of reach because it is not mounted, or because the forced command fixes the
socket path, not because of the UID.
Never mount the private state, owner socket or Docker socket into a delegated
client. The OS owner and anyone able to read owner state remain trusted.

SIGTERM drains accepted jobs. After a crash, the exclusive daemon instance
removes its own stale sockets and marks interrupted jobs failed, without replay.
Run `control serve` under an owner-configured service supervisor if needed.

## Owner bootstrap

Each invocation accepts one newline-terminated JSON request through stdin:

```sh
CONTROL_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/alphagsm/control"
printf '%s\n' '{"protocolVersion":1,"operation":"resource.register","params":{"serverName":"voice"}}' |
  alphagsm control request --socket "$CONTROL_STATE/owner.sock"
```

For an existing container, use `resource.adopt` with `name` and `containerId`
(the full Docker ID chosen and inspected by the owner). The returned resource
`id`, rather than a container name, is used in grants.

Send `client.create` with `params: {"name":"Community operator"}` to the owner
socket. The result returns `clientId` and a one-time `credential`. The broker
persists only its digest. Deliver this result privately, using a protected stdin
pipe or file created with permissions 0600. Do not put credentials in argv,
environment variables, repositories, shell history or ordinary job output.

A Desktop import profile looks like this; all values below are placeholders:

```json
{
  "protocolVersion": 1,
  "socketPath": "/run/alphagsm-clients/control.sock",
  "clientId": "CLIENT_ID_FROM_BOOTSTRAP",
  "credential": "ONE_TIME_PRIVATE_CREDENTIAL"
}
```

For SSH add `nodeId`, the ID of a saved Desktop SSH machine; `socketPath` then
refers to the Linux node. For local use omit `nodeId`. Desktop stores the profile
in the OS credential store and returns only metadata after import. Use
**Settings → Server access** to import and operate granted servers. Denial never
falls back to unrestricted local or SSH administration.

Issue a root grant through the owner socket:

```json
{
  "protocolVersion": 1,
  "operation": "grant.issue",
  "params": {
    "recipient": "CLIENT_ID_FROM_BOOTSTRAP",
    "resources": ["REGISTERED_RESOURCE_ID"],
    "actions": ["status", "logs", "restart"],
    "expiresAt": 1900000000,
    "canDelegate": false,
    "depth": 1
  }
}
```

Replace the example expiry with a Unix timestamp in the next 30 days. A child
grant includes `parentId`, uses its issuer's own credential on the delegated
socket and names a separately bootstrapped recipient identity.

## Versioned application protocol

Requests contain `protocolVersion: 1`, `operation`, `params` and, on the delegated
socket, `clientId` and `credential`. Unexpected fields and operations are denied.
Owner requests must not include client credentials.

Successful responses are `{"ok":true,"result":...}`. Failures are
`{"ok":false,"error":{"code":"denied","message":"Access denied."}}`.
Errors use fixed public messages, without raw Docker errors or submitted secrets.
The CLI exits nonzero on a failure envelope. Clients must parse that envelope and
stop on denial or an unsupported version.

| Operation | Parameters | Result |
| --- | --- | --- |
| `capabilities` | none | version, actions, listener mode, managed modules |
| `access.list` | none for delegated clients; owner may set offset/limit | accessible resources and grants; no private runtime profile |
| `server.status` | resourceId, grantId | containerId and running |
| `server.logs` | resourceId, grantId, optional lines (1–200) | stdout and stderr text |
| `server.start`, `server.stop`, `server.restart` | resourceId, grantId | accepted job |
| `job.get` | jobId | authorized status and fixed error text |
| `logs.follow` | resourceId, grantId, optional lines (1–200) | bounded JSONL stream |
| `grant.issue` | recipient, resources, actions, expiresAt, optional parentId/canDelegate/depth | grant |
| `grant.revoke` | grantId | acknowledgement |

Additional owner operations are `client.create`, `client.revoke`,
`resource.adopt`, `resource.register`, `resource.reconcile`,
`resource.revoke-access` and `audit.list`. Owner listings distinguish direct
revocation and effective activity, including ancestor/principal validity.

Only one lifecycle job per resource is accepted at a time, with a bounded global
queue. An accepted action finishes safely if its grant is subsequently revoked;
new requests and job reads require current authorization. Streams recheck grants
every second and close within five seconds after revocation, including slow
readers. Each stream lasts at most 60 seconds or 1 MiB before reauthorization.
Requests are limited to 64 KiB and connections to 32 per listener. Each delegated
identity can receive and issue up to 256 active grants, with at most 256 accessible
resources. Issued history includes every active grant and the latest 128 inactive
grants; audit listing returns the latest 500 records. New grants are admitted only
when each affected delegated access snapshot fits a 512 KiB serialized byte
budget. This includes graph edges and escaped Unicode, with headroom below the
transport limit. Owner listings use pages of at most 64 resources/grants; follow
`page.nextOffset` with the same `limit` until it is null. The initial
Desktop page refreshes status and recent log snapshots using bounded requests;
the protocol also supports streaming subscriptions for other clients.

## SSH and recovery

Desktop uses saved pinned host keys, noninteractive SSH, no PTY and stdin-only
credentials. A dedicated SSH identity also needs server-side restrictions to
remove shell authority. An OpenSSH authorized-key example is:

```text
restrict,command="/usr/local/bin/alphagsm control request --socket /home/OWNER/.local/state/alphagsm/control/clients/control.sock" ssh-ed25519 PUBLIC_KEY
```

Add this line to the **owner's** `authorized_keys`, with the tester's public key
and the real client socket path. The sockets accept only the owner's Unix user,
so a separate SSH account cannot connect. The forced command is what keeps this
key away from the owner socket: OpenSSH runs it whatever command the client asks
for, so the key can reach only the client socket. Never give a tester a key
without `restrict,command=`, because that is a full shell as the owner with
owner-socket and Docker access. The owner must verify the SSH server supports
these options. A normal full-shell SSH key keeps its shell authority
independently of the grant.

If a managed job crashes after changing Docker but before saving its identity,
the owner inspects the runtime and calls `resource.reconcile` with `resourceId`.
This explicitly reapproves its current profile and revokes every prior grant
that touches the resource. It is refused while jobs are active. Issue fresh
grants after review. Adopted replacements require a new resource registration.

For offline OS-owner migration, first call `resource.revoke-access` for every
transferred resource, stop the daemon and drain accepted jobs, then migrate the
private state and persistent files with their filesystem ownership. The new
owner reviews resources before issuing fresh identities and grants. This first
version has one OS owner per node, not a hosted multi-owner transfer API.

The legacy manager remains a trusted administrator while it has the raw Docker
socket. This feature does not contain a compromised legacy manager. Hosted
operations still belong behind platform authentication → controller → node API;
this Unix broker is not an internet-facing replacement.

See [standards and reused components](control-standards.md) for exact compatibility
claims, machine-readable schemas and planned sandbox provider integrations.
