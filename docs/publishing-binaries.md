# Publish AlphaGSM binaries

Core binary builds and a published release are separate steps. PR builds provide
GitHub Actions artifacts. Desktop installers require a genuine published core
release and an exact six-target release pin.

## Publish from GitHub Actions

After the publishing workflow change has been reviewed and merged:

1. Open **Actions → AlphaGSM Release → Run workflow**.
2. Select the repository's default branch (`master`).
3. Enter a new version such as `0.1.0`, using `MAJOR.MINOR.PATCH`.
4. Enable **Publish after all validation succeeds**, then run the workflow.

Leaving Publish disabled performs a build-only dry run, including verification
of all six target asset sets. Dry runs can use a review branch, never create
release proof, and create neither release nor tag. Manual publication from a review branch or tag ref is rejected.
A maintainer can still push a matching `vMAJOR.MINOR.PATCH` tag whose commit belongs
to the default branch's history; tag-triggered publishing uses the same gates.

Version/source preflight runs before the expensive validation matrix. Publication
then waits for complete source/game validation and the six native Linux, Windows
and macOS x64/ARM64 build/acceptance jobs. Existing signing credentials are used
when configured. Without a signing identity, the binaries remain unsigned and the
release notes disclose that fact.

Before GitHub receives release assets, the workflow requires exactly six original
executables, their SHA-256 sidecars and dependency inventories, plus six desktop
ZIPs and ZIP sidecars. Embedded source revision, target, version, executable bytes,
configuration and redistribution notices must agree. Unrelated files are rejected.
The verified set receives GitHub build-provenance attestations.

Uploads are staged as a private draft. The publisher downloads the draft assets
again and compares their bytes with the verified originals before making the
release public. A failed transfer or comparison leaves the release unpublished.
The release tag is created from the validated commit when publishing manually;
no separate tag-push step is required.

## Retry and version safety

An interrupted draft can be retried only for the same version/source identity and
expected asset names. Published versions are never overwritten. If a version tag
already points to another commit, publication fails. Use a new version for changed
source. Publishing jobs for one version are serialized without canceling an
in-progress publication.

## Connect Desktop to the release

Once the core release is public, use Desktop's `pin-alphagsm-release.py` with the
published tag and exact revision, commit its verified six-target lock, then run
Desktop's native installer workflow. Core publication does not fabricate that
lock or substitute CI artifacts for published assets. Core and Desktop version
numbers are independent.
