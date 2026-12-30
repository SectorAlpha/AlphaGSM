# Free Windows signing configuration

These are reviewable configuration inputs, not an active signing account or
provider approval. Production Windows signing remains explicitly disabled by
`release/native-signing-policy.json` until the owner completes enrollment.

After SignPath Foundation accepts the project:

1. Create a project linked to this exact GitHub repository, with a production
   signing policy and named approvers. Authorize its GitHub connector only for
   the intended repositories. Require hosted builds and approved source history.
2. Import `core-executable.xml` and validate it with the provider against actual
   x64 and ARM64 candidates. It signs only the exact version/architecture file
   and requires our PE product metadata. Do not substitute an unrestricted rule.
3. Configure `SIGNPATH_ORGANIZATION_ID`, `SIGNPATH_PROJECT_SLUG`,
   `SIGNPATH_SIGNING_POLICY_SLUG` and `SIGNPATH_ARTIFACT_CONFIGURATION_SLUG` as
   release-environment variables. Store `SIGNPATH_API_TOKEN` directly as a secret;
   never include its value in this directory or an exported provider policy.
4. Require owner-selected environment reviewers and branch restrictions. The
   `release-signing` workflow environment name does not itself create reviewer
   protection. Confirm repository settings before activation.
5. Record the approved exact certificate subject in the reviewed native policy,
   validate a production-trusted candidate, then review changing Windows mode
   from `unsigned-bootstrap` to `signpath-required`.

The official action submits an uploaded GitHub artifact ID with trusted version
and architecture parameters. Native checks run before executing returned bytes
and again after lifecycle acceptance. Final checksums and ZIPs describe them.
Failed requests or signatures are errors once signing is required.

Provider schema acceptance, actual certificate trust and renewal behavior are
external acceptance gates. XML inspection and mocked CI do not establish them.
See the [policy](../../docs/releases/code-signing-policy.md) and
[recovery instructions](../../docs/releases/release-recovery.md).
