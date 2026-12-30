# Testing AlphaGSM without risking your own computer

This page is for testers. It says what you can try today, what is still being
prepared, and what to send back. The details live in
[the QA sandbox guide](qa-sandbox.md) and
[delegated container control](delegated-control.md).

## The short version

| Way to test | Risk to your computer | Ready? |
| --- | --- | --- |
| Use a game server someone else hosts, with restricted access | None. You get a few named actions, not a shell | Yes, once the host shares access with you |
| Windows Sandbox on your own Windows PC | Low. A throwaway Windows that is wiped when you close it | Yes, with the [Windows Sandbox kit](../qa/windows/README.md). Builds are unsigned for now, so you check them by SHA-256 |
| A disposable Linux virtual machine | Low. Runs on a prepared test machine, not yours | Not yet: it needs a prepared KVM test machine |
| The restricted Docker CLI lane | Low, but it shares the host's kernel | Only on a prepared test machine, and offline: it cannot download games |

If you only want to try AlphaGSM with no risk, start with the first row.

## Test on a hosted server with restricted access

The server's owner (the "host") runs AlphaGSM on their own Linux machine, then
gives you a small access profile for one or more of their servers. With it you
can:

- check whether a server is running
- read its recent logs
- start, stop or restart it

That is all. You get no shell, no Docker access, no files and no other servers.
Access expires on its own, within at most 30 days, and the host can revoke it at
any time. Anything you try outside those actions is refused and logged; AlphaGSM
never falls back to wider access.

**What you need from the host**

1. An access profile. It is a short piece of JSON containing a one-time private
   credential. Ask for it to be sent privately, never in a public channel.
2. If you connect from another computer, which is usual: an SSH login that the
   host has locked down so it can only run the AlphaGSM access command, and the
   host key fingerprint of their machine so you can confirm you are connecting to
   the right one.

**With AlphaGSM Desktop**

1. Add the host's machine as an SSH machine in Desktop. Check that the host key
   fingerprint Desktop shows matches the one the host gave you.
2. Open **Settings → Server access** and import the profile. Desktop keeps the
   credential in your operating system's credential store and never shows it again.
3. Open a shared server. Try `status`, then `logs`. Try `restart` if the host
   granted it.
4. Try something you were not granted. It should be refused with a clear message.

Desktop installers are not published yet, so for now this route needs a Desktop
build from the AlphaGSM Desktop repository.

**Without Desktop**

The same profile works with the `alphagsm control request` command over SSH.
The [delegated control guide](delegated-control.md) shows the request format.

## Before you run an AlphaGSM container image yourself

Check it first. Once the release-trust change is merged, every runtime image
built from AlphaGSM's default branch carries signed build provenance. You can
check it with no GitHub account; see `docs/verify-runtime-images.md`. Pull the
image by the digest the check prints, not by a tag such as `latest`, because a
tag can change after you check it. An image that says `NOT VERIFIED` should not
be run.

## What to send back

The most useful reports say:

- what you tried, in order, and what you expected
- what happened instead, with the exact message, and a screenshot for Desktop
- the server's recent logs, from the `logs` action
- how long it took from receiving the profile to your first successful `status`
- your operating system, and the Desktop version if you used Desktop

Never paste the access profile or its credential into a report. If you think it
leaked, tell the host so they can revoke it.

For the Windows Sandbox and Linux VM lanes, once they are available,
`alphagsm qa report RUN_ID` exports a bounded, redacted report of a run.

## For hosts: sharing a server safely

Follow [delegated container control](delegated-control.md) on the Linux machine
that runs the servers:

1. Start the broker with `alphagsm control serve`, as the user that owns the servers.
2. Register the server as a resource, create a client identity for the tester,
   and issue a grant that lists only the actions you want them to have, with a
   short expiry.
3. Send the tester the profile privately. Add the tester's SSH key to your own
   account with a `restrict,command=` forced command that runs only
   `alphagsm control request` on the client socket, as shown in that guide.
   Never add it as a normal shell login.
4. Revoke the grant or the client when testing ends.

Use a test server, not one your community depends on: a tester with `stop`
access can stop it.
