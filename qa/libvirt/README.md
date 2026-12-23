# Prepared Linux VM runner

The executable adapter uses libvirt/QEMU KVM domain UUIDs, cloud-init NoCloud and
the QEMU guest agent. It does not install a hypervisor, create a storage pool,
configure production nodes or claim hosted-runner nested virtualization works.

An owner prepares a dedicated Linux x86_64 runner with `virsh`, QEMU/KVM,
`cloud-localds`, `lvs` observation permissions and a dedicated logical LVM pool.
The approved raw Ubuntu base image contains cloud-init, qemu-guest-agent,
Python 3, Java matching the pinned game artifact and no production credentials.
Only thick linear/striped block volumes are accepted; directory/sparse/thin pools
or missing kernel evidence fail before candidate transfer. Each volume records
its provider key and immutable LVM UUID. Domain cleanup always selects its full
UUID and verifies the private ownership nonce before mutation.

The owner supplies the pool UUID and base image identity outside the candidate
manifest. Candidate input cannot choose a hypervisor URI, XML, host mount or
provider command. A prepared invocation is:

```sh
alphagsm qa run minecraft-qa.json \
  --vm-pool "$QA_POOL_UUID" \
  --vm-base-image "$QA_TRUSTED_BASE_IMAGE" \
  --vm-base-sha256 "$QA_TRUSTED_BASE_SHA256"
```

`qa preflight` with the same options boots only the independently approved base,
checks actual CPU/RAM cgroups and block identities, then destroys its owned
resources without transferring the candidate. The VM profile permits one live
VM per private registry to preserve host headroom; the owner also reserves at
least one host CPU, 1 GiB available RAM and 1 GiB pool space.

The memory budget includes a 512 MiB VMM reserve (8 GiB host budget gives 7.5 GiB
guest RAM). The disk budget includes a 4 MiB read-only seed volume. The first
profile has no NIC and no host filesystem shares. Approved executable/JAR bytes
transfer through the guest agent only after required controls pass. The trusted
tester runs the candidate as an unprivileged `qa` user, uses `/home/qa` and the
normal default server folder, and checks the real Minecraft status protocol.
Raw command output is counted against the guest log budget and never exported.
The host exports only bounded allowlisted step results.

Guest process counts remain unknown; requesting them as mandatory denies this
profile. Remote multiplayer/Desktop connectivity needs a separately enforced QA
network profile and is not established by the no-NIC lifecycle. Complete KVM
provisioning and Minecraft acceptance still require a configured dedicated runner.
Hosted CI validates contracts and records that live acceptance as unavailable.

Review Mojang's EULA before explicitly setting `vm.acceptEula`. The example is
not executable until approved artifact paths and SHA-256 values replace its
placeholders. A checksum identifies the approved candidate; it is not a publisher
signature claim. Keep the independent trusted base approval separate from it.
