# Release signing policy

AlphaGSM is GPL-3.0-or-later. Official downloads come from
[SectorAlpha/AlphaGSM Releases](https://github.com/SectorAlpha/AlphaGSM/releases).
Signing authenticates the publisher and final bytes; it does not certify that
software contains no defects or that a game server cannot affect its host.

## Separate protections

- SHA-256 inventories detect byte changes. Their authenticity comes from the
  signed release manifest, not from downloading a checksum beside a binary.
- Standard GitHub/Sigstore build provenance authenticates the release manifest,
  source revision, workflow and payload inventory. Consumers verify those claims
  before replacing a binary or recording a Desktop core pin.
- Windows Authenticode identifies a native publisher to Windows. It is separate
  from build provenance and from Desktop's Tauri updater signatures.
- macOS Developer ID/notarization is optional during the current bootstrap.
  Our current macOS downloads are explicitly unsigned by Apple Developer ID and
  unnotarized. Platform-generated ad-hoc signatures do not identify a publisher.
- Linux downloads use provenance verification. No universal Linux publisher
  certificate is implied. Package-repository signing is a separate distribution
  concern.

## Free Windows signing

The preferred provider is [SignPath Foundation](https://signpath.org/), subject
to its [eligibility and security conditions](https://signpath.org/terms).
Do not describe the project as approved or sponsored before approval is received.
No paid provider is selected automatically.

The initial reviewed policy is `unsigned-bootstrap`: Windows packages are
clearly labelled as lacking Authenticode. This accommodates the provider's
requirement for a project already released in the form to be signed. Generic
release authenticity remains mandatory. Once provider enrollment is accepted,
a reviewed policy change selects `signpath-required`; missing credentials,
denied signing requests or invalid signatures then block publication rather
than falling back to unsigned output.

Production signing must be restricted to approved source and GitHub-hosted
workflows for this repository. The official SignPath action submits the uploaded
GitHub artifact ID, and downloaded signed output undergoes native verification
and lifecycle acceptance before packaging. Provider-held keys remain in its HSM.
Sign only first-party artifacts maintained by the project. Verify upstream
signatures where applicable; do not re-sign third-party game executables or claim
their publishers' identities.

The project owner records committers/reviewers and signing approvers before
provider activation. Contributors and approvers must satisfy the provider's MFA,
review and approval requirements. After acceptance, publish the exact provider
credit and approved publisher identity with the owner-approved team roles.

## Maintainer onboarding checklist

1. Prepare runnable release URLs, descriptions, source/license links, dependency
   notices, uninstall instructions and an accurate privacy statement for both
   AlphaGSM and Desktop. Include automatic update checks and the network activity
   performed by underlying game/content installers; do not promise no networking.
2. Review and submit the free provider application through the project owner.
   This documentation does not submit an application or install a GitHub App.
3. Authorize the provider GitHub App only for the intended repositories, configure
   exact artifact/product/version restrictions, and name production approvers.
4. Store a signing-request token directly in the protected release environment.
   Organization/project/policy identifiers are public configuration, not private
   keys. Never paste provider credentials into an issue, pull request or chat.
5. Verify the configured publisher, certificate chain and timestamp using native
   Windows tooling on final executables and installers, including ARM64 output.
   Certificate renewal must retain an approved publisher identity; do not rely
   solely on a short-lived leaf certificate thumbprint.
6. Obtain a production-trusted candidate, test the installed bytes, then review
   the policy cutover. A mock or provider test certificate cannot satisfy it.

## Provenance and publication

The standard attestation bundle is `release-manifest.sigstore.json`; the
authenticated inventory is `release-manifest.json`. Both are attached beside the
30 native payload/checksum/inventory assets covering six platform targets.
Proof files are separate from the strict native payload directory. No proof
authenticates itself.

Build and signing operations finish before final hashes, ZIP metadata, updater
signatures and attestations are created. Uploads remain a draft until all assets
are downloaded again and both proof and bytes verify. Published versions are
immutable to the publisher. Enable GitHub immutable-release settings only after
the complete draft flow is verified and before an owner publishes that version.

Runtime container images use OCI content digests and GitHub build attestations
from `build-runtime-family-images.yml`. A digest pins content; it alone does not
identify who published it. Delegated container-control authorization is a
separate policy boundary. Local CI image builds are labelled as local builds,
not as signed published images.

## Verify an initial download

Verify the downloaded manifest/proof and matching binary before its first run.
The official GitHub CLI can verify provenance while constraining the repository,
signing workflow and expected source revision. The hardened frozen AlphaGSM
updater includes its maintained verifier and requires no GitHub login or separate
Python/GitHub CLI installation for public-release updates.

Older checksum-only clients cannot gain this protection retroactively. Install
the first hardened client using independently verified official release assets.
If verification fails, retry from official releases; do not bypass it.

See [release recovery](release-recovery.md) for key and credential incidents.
See [chain of trust](chain-of-trust.md) for a diagram of who signs and checks each
download, and what each compromise would break.
