# Native Sandbox client check

Follow the [public tester flow](../../docs/qa-sandbox.md#windows-native-client-flow).
Generate XML with `alphagsm qa wsb --input C:\AlphaGSM-QA-Input`; it maps only
that folder read-only and disables networking/redirection by default.

Generation is covered by contract tests. It does not launch Windows Sandbox or
claim CPU/disk quota enforcement. A supported edition/feature/virtualization check
and actual signed installer onboarding must be recorded on an owner-provisioned
Windows runner. No trusted self-hosted runner executes candidate code directly.
