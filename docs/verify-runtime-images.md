# Verify an AlphaGSM runtime image before you run it

AlphaGSM's container runtimes are published on GitHub Container Registry as
`ghcr.io/sectoralpha/alphagsm-<family>-runtime`. Each image built from the
default branch carries signed build provenance: a standard
[SLSA v1](https://slsa.dev/spec/v1.0/provenance) statement in a
[Sigstore](https://www.sigstore.dev/) bundle, attached to the image's digest
as an OCI referrer.

`src/core/image_trust.py` checks that evidence. You do not need a GitHub
account, a registry login or Docker for the check itself.

## What a pass means

A pass means all of the following are true:

- The image digest you got is the one the provenance names, and every
  registry byte that was fetched matched its digest.
- Sigstore's public roots verify the signature, the certificate and the
  transparency-log inclusion. This uses the maintained `sigstore` Python
  library; AlphaGSM adds no cryptography of its own.
- The signer is AlphaGSM's runtime-image workflow
  (`.github/workflows/build-runtime-family-images.yml`), running on a
  GitHub-hosted runner from `refs/heads/master` of `SectorAlpha/AlphaGSM`.
- The statement records the exact source commit, and the signing certificate
  records the same commit.

A pass does not mean the image is free of bugs or vulnerabilities. It means
you are running what AlphaGSM's public workflow built from public source.

## Run the check

```bash
git clone https://github.com/SectorAlpha/AlphaGSM.git
cd AlphaGSM
python3 -m venv .verify && . .verify/bin/activate      # Windows: .verify\Scripts\activate
python -m pip install --require-hashes --only-binary=:all: -r requirements-release-trust.lock
python src/core/image_trust.py ghcr.io/sectoralpha/alphagsm-java-runtime:latest
```

A verified image prints something like:

```text
Verified ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:…
Built from SectorAlpha/AlphaGSM commit …
Build run: https://github.com/SectorAlpha/AlphaGSM/actions/runs/…
Use the digest, not the tag, so the image cannot change after this check:
  docker pull ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:…
```

The exit code is `0` only for a verified image. Anything else prints
`NOT VERIFIED: …` and exits `1`; do not run that image.

Pull and run by the printed digest. A tag such as `latest` can move to a new
image at any time, including between your check and your `docker pull`.

The families are `java`, `quake-linux`, `service-console`, `simple-tcp`,
`steamcmd-linux`, `wine-proton` and `docker` (the manager image).

## Current status

Provenance is attached only to images built after the release-trust change
reached the default branch. Older images, including the current `latest` tags
until the next default-branch build, report `NOT VERIFIED` because they have no
provenance. That result is correct. It does not mean those images were tampered
with, but it does mean they cannot be verified.

## Why not `gh attestation verify` or `cosign`?

Both are fine if you already use them. They check the same standard evidence:

```bash
gh attestation verify oci://ghcr.io/sectoralpha/alphagsm-java-runtime@sha256:… --repo SectorAlpha/AlphaGSM
```

`gh` needs you to be logged in to GitHub, and by default it accepts any
workflow in the repository. The AlphaGSM checker needs only anonymous registry
access and pins the exact signer workflow, branch and runner type for you.

## How it works

1. GHCR issues an anonymous pull token for the public repository.
2. The image manifest is fetched and its SHA-256 becomes the digest under test.
   If you passed a digest, the bytes must match it.
3. GHCR does not serve the OCI 1.1 referrers API. It uses the standard tag
   fallback instead, `sha256-<digest>`, which lists attached artifacts. Only
   entries of type `application/vnd.dev.sigstore.bundle.v0.3+json` are
   considered.
4. Each bundle manifest is checked by digest. It must name the image digest as
   its `subject`, and its bundle blob is checked by digest too.
5. `sigstore.verify.Verifier.production().verify_dsse` verifies the bundle
   against the signer policy in `src/core/image_trust_policy.json`. The
   statement is then checked against the same policy and the image digest.

The test suite runs this same path against GitHub's own `actions/actions-runner`
image, which is attested by the same `actions/attest-build-provenance` action.
It also checks that AlphaGSM's policy rejects that genuine evidence from another
project, and that changed signatures or payloads fail even when every registry
digest is recomputed to match.
