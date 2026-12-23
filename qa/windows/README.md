# Native Sandbox client check

Follow the [public tester flow](../../docs/qa-sandbox.md#windows-native-client-flow).
Generate XML with `alphagsm qa wsb --input C:\AlphaGSM-QA-Input`; it maps only
that folder read-only and disables networking/redirection by default.

Generation is covered by contract tests. It does not launch Windows Sandbox or
claim CPU/disk quota enforcement. A supported edition/feature/virtualization check
and actual signed installer onboarding must be recorded on an owner-provisioned
Windows runner. No trusted self-hosted runner executes candidate code directly.


`qa windows-launch` adds an explicit executable launch path on a capable host.
It requires the exact artifact SHA-256, valid Windows Authenticode and the
independently expected publisher certificate thumbprint. It maps a sealed copy,
never the original download folder, and reports CPU/disk/lease as unknown.
After the user closes Sandbox, `qa windows-cleanup PROFILE_ID` removes only the
recorded copy/configuration. Neither launch nor unit tests claim native GUI
acceptance. The owner-provisioned Windows runner remains an external prerequisite.
