# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use the private form instead: the repository's
**Security** tab, then **Report a vulnerability**. Say which version or commit you tested,
how to reproduce the problem and what an attacker gains.

## Scope

In scope is everything that lets a network peer or a USB device get the screen, inject input,
get around the approval prompts or the limits for unapproved connections, or crash or hang
the server.

Known limitation, no need to report it: traffic on the LAN is **not encrypted**. Anyone who
can observe the network can read the screen contents and the input, and can copy the device
ID that `--approval remember` relies on. See the Security section of
[README.md](README.md).
