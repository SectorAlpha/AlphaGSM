# Chain of trust

This page shows who signs each AlphaGSM download, what checks it, and what a
compromise of each part would break. Each check fails closed: a download that
fails verification is not installed, and there is no fallback to checksums.

The short version: there are four independent trust roots, and no key that
signs a release lives on a developer's machine. But each product is accepted
on one signature, not two. GitHub hosts the source, the build, the signing
identity and the downloads, so it is a shared single point of failure.

## Release chain

```mermaid
flowchart LR
  subgraph GH["GitHub: shared dependency"]
    direction TB
    SRC["Pull request to master<br/>1 approval, passing checks"] --> RUN["GitHub-hosted runner<br/>hash-locked dependencies"]
    RUN --> ENV["release-signing environment<br/>approval rules: not set yet"]
    RUN --> IMGB["Runtime image workflow<br/>on master"]
  end

  ENV --> CORE["Core binaries<br/>6 platforms"]
  ENV --> WIN["Windows installers"]
  DESK["Desktop app<br/>alphagsm-desktop releases"]
  IMGB --> IMG["Runtime images<br/>GHCR"]

  CORE -->|signed by| S1["Sigstore provenance<br/>short-lived certificate,<br/>public transparency log"]
  DESK -->|signed by| S2["Tauri updater signature<br/>maintainer's minisign key"]
  WIN -->|signed by| S3["Authenticode<br/>SignPath HSM, CA-issued"]
  IMG -->|signed by| S4["Sigstore provenance<br/>attached to the image digest"]

  S1 -->|checked by| V1["AlphaGSM updater<br/>repo, workflow, branch<br/>and commit must match"]
  S2 -->|checked by| V2["Desktop updater<br/>key built into the app"]
  S3 -->|checked by| V3["Windows and the<br/>QA Windows launcher"]
  S4 -->|checked by| V4["image_trust.py or<br/>gh attestation verify"]

  classDef pending stroke-dasharray: 5 5
  class S3,ENV pending
```

Dashed boxes are not in force yet. The `release-signing` environment named by
`binary.yml` has not been created in the repository settings, so it has no
required reviewers yet. Authenticode is not live: Windows downloads are labelled
`unsigned-bootstrap` until SignPath approves the project. See the
[signing policy](code-signing-policy.md). Desktop is built in its own
repository, which is also hosted on GitHub. Runtime image verification is
described in [Verify runtime images](../verify-runtime-images.md).

## What each compromise would break

| If this is compromised | What it breaks | What still holds | Single point? |
| --- | --- | --- | --- |
| A certificate authority's private key | Windows publisher identity (Authenticode), once live | Core and Desktop updates use no CA. Sigstore's certificate authority issues short-lived certificates and records each one in a public log, so a forged one is visible | No |
| The GitHub organisation or owner account | Could merge code, approve the release environment and build releases that every check accepts | One required approval on master, though the owner can bypass it, and a public Sigstore log entry for every signature. Owner approval for `release-signing` and immutable releases are planned, not on yet | **Yes** |
| The Tauri updater key | Forged Desktop updates | Core binaries and runtime images. The [recovery runbook](release-recovery.md) covers incidents; replacing the key strands already-installed apps | **Yes, for Desktop** |
| Sigstore unavailable | Core updates and image checks stop | Nothing installs unverified | Availability only |
| A third-party GitHub Action's tag moved | Code running inside a workflow | Build, attestation and signing steps pin exact commits | Partly; see known gaps |
| A PyPI, npm or crates.io package | A malicious new version, once someone upgrades to it | Hash-locked files cannot be swapped under an existing version | Partly |

## Known gaps

- **Release approval is not enforced yet.** Create the `release-signing`
  environment with required reviewers, restricted to the default branch and
  release tags, before the first release. Without it, a signing job runs
  without approval. Enable immutable releases once the draft flow is verified.
- **One signature per product.** The roots are independent of each other, but
  no product yet needs two of them to agree. A planned step is for the Desktop
  updater to require both its Tauri signature and Sigstore provenance, so a
  leak of either alone is not enough.
- **GitHub hosts everything.** There is no independent mirror or second
  builder. Reproducible builds checked by a builder outside GitHub would be the
  step after the one above.
- **The release workflow's test gate uses tag-pinned actions.** `release.yml`
  runs `unittest.yaml` as a gate, and that workflow refers to third-party
  actions by version tag, not by commit.
- **Dependency update automation is not configured.** `.github/dependabot.yml`
  is still the unfilled template.
