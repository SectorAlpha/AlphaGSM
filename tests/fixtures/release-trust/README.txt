Public Sigstore DSSE compatibility fixture copied unchanged from cli/cli commit
6fa5b58fbc9b54cb7fd57e63ad6315864467598b, pkg/cmd/attestation/test/data/:
- reusable-workflow-attestation.sigstore.json -> upstream.sigstore.json
- reusable-workflow-artifact -> upstream.whl

The GitHub CLI upstream license is retained in LICENSE-cli.txt.
This public attestation names malancas/attest-demo; it is NOT AlphaGSM release
proof. CI verifies it with the maintained Sigstore verifier and official gh,
then checks modified signature/payload and AlphaGSM policy rejection. The
certificate is checked at authenticated signing time, not wall-clock expiry.
These fixtures do not depend on expiring GitHub Actions artifact storage.
