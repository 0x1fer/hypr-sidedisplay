# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use the private form instead: the repository's
**Security** tab, then **Report a vulnerability**. Say which version or commit you tested,
how to reproduce the problem and what an attacker gains.

## Scope

In scope is everything that lets a network peer or a USB device get the screen, inject input,
get around the approval prompts or the limits for unapproved connections, or crash or hang
the server.

Known limitation, no need to report it: traffic on the LAN is **not encrypted** (over
Tailscale, WireGuard encrypts it). Anyone who
can observe the network can read the screen contents, the audio and the input, and can copy
the device ID that `--approval remember` relies on (never for addresses in `100.64.0.0/10`,
where the ID lets nobody in and is not saved as a permission, also with `--tailscale off`; it
is still saved with the monitor position in `layouts.json`). See the Security section of
[README.md](README.md).

## The model name is not trusted

A viewer names its own model and device ID, and either can be faked. `[device."MODEL"]`
sections of the configuration file therefore cannot change who gets in or how the server
listens, and can only turn `view-only` on. Do not rely on a device section to keep input
away: a viewer that names another model does not get it. Use the top-level `view-only`.
A faked device ID also gets that device's remembered monitor position.
Likewise, do not rely on a device section to keep audio away; use the top-level `audio`.

## Audio

An audio connection is taken only next to an approved display session with the same address and
device ID (over Tailscale: the same verified node), one per session, and nothing it sends is
acted on. On an ordinary network the address and the ID are no proof: whoever can use both, for
example another program on the approved device or behind the same NAT that knows the ID, gets
the computer's audio and replaces the device's audio connection. `--audio off` rules this out.

A client with the hypr-sidedisplay extension (see PROTOCOL.md) gets the audio on the display
connection itself, over USB too. It is heard only while that connection is approved, and
`--audio off` applies to it as well. While it listens, no audio connection is taken next to
its session; at other times the rule above applies to it like to any display session.

## Tailscale devices

A device allowed with "Always allow" gets the screen, and input unless it was allowed
view-only, **without anyone at the computer**. What this trusts:

* the kernel's report that the connection arrived on `tailscale0`, from `100.64.0.0/10`;
* the local `tailscaled`, asked with `tailscale whois`, and with it your Tailscale account,
  its identity provider and the coordination server, which decide which node has which
  address and key;
* the Tailscale node as a whole. Every app and user on it can connect with its permission,
  and so can **other machines that are NATed behind it** (for example through a router or a
  hotspot that runs Tailscale and masquerades): they look like that node.

The device ID and model name the viewer sends play no part.

If the tablet is lost or stolen:

1. run `./sidedisplay.py forget-tailscale <name>` (or `all`) on the computer, which also ends
   its session (if the command warns that sessions were not closed, stop the server), and
2. remove the device from your tailnet in the Tailscale admin console.

Do both: after step 1 alone the device can still reach the port and raise a prompt; after
step 2 alone the saved permission stays, and an open session ends only when its connection
times out. `--tailscale off` ignores all saved permissions.

## Control socket

`status`, `disconnect` and `forget-tailscale` use a Unix socket in `$XDG_RUNTIME_DIR` (mode 0600). The server
also checks that the peer has its own user ID. Every program of that user can list and
disconnect viewers. From the answer to `disconnect` on, that viewer's input is ignored and
it cannot be approved any more. The one exception is answered with "closing": a key that the
kernel has not finished writing.
