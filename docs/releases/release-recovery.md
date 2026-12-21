# Release verification and recovery

## Failed release

Leave incomplete uploads as a draft. Retrying is allowed only for the same
version/source identity and expected assets. A changed source requires a new
version. Never replace an asset in an already published release to add a signature;
the signed bytes, hashes and provenance would no longer describe the same set.

Before approving publication, record the exact source SHA, six-target artifact
coverage, final-byte verification results and native signing status. macOS may
remain unsigned/unnotarized under the disclosed policy. Windows native signing
is production-grade only after actual provider approval and trust validation.

## Provider or workflow compromise

1. Halt publication and preserve public hashes, workflow/run IDs and provider
   request IDs. Keep private evidence out of public issue attachments.
2. Revoke affected signing-request tokens and provider grants. Review the exact
   repositories, source refs, workflow revisions and requests that had access.
3. Determine which public versions/assets were affected. Coordinate certificate
   revocation with the signing provider when required, and publish accurate
   guidance through trusted project channels.
4. Restore reviewed source, rotate only affected credentials directly in the
   protected environment, rerun native acceptance and provenance verification,
   then publish a new version after the normal GitHub reviews.

The code does not export or back up provider HSM keys. Keep ownership/recovery
access for the provider account under the organization's approved controls.

## Desktop updater key

Desktop's Tauri updater key is distinct from Windows code-signing credentials.
Keep an encrypted offline backup with named recovery owners. Verify the backup
operationally using a harmless signing challenge and the public key embedded in
the app; never print the private key or upload a backup as a CI artifact.

Do not rotate that key merely to fix a failed build. Existing installations trust
their embedded public key. If a valid old key remains trusted, a carefully reviewed
bridge release can introduce the next key. If the key is lost or compromised and
an authenticated bridge is unavailable, require a verified manual reinstall.
Never accept a replacement public key solely because an update feed supplies it.

## User-visible failure

An update verification failure leaves the current installation in place. Retry
the download or obtain the correct platform package from the official project
release. Report version, platform and the public error message; do not send SSH
credentials, game passwords, signing material or complete environment dumps.

Uninstalling/reinstalling an application must not silently delete game libraries
or server data. Backups and game-data recovery remain separate operations.
