"""Labs Provenance v1 CLI commands: pf keygen, pf sign, pf verify."""

import sys

from pirateface.provenance import commands, sshsig, verify


def register(subparsers):
    kg = subparsers.add_parser(
        "keygen",
        help="generate an Ed25519 provenance signing keypair",
        description="Generates an OpenSSH Ed25519 keypair locally, prints its SHA-256 fingerprint and "
        "allowed_signers line, and attempts silent registration staged as unanchored (never blocks offline).",
    )
    kg.add_argument("--org", help="organization namespace for this signing key (e.g. acme)")
    kg.add_argument("--domain", help="optional organization domain for web or DNS TXT anchoring (e.g. acme.ai)")
    kg.add_argument("--out", metavar="PATH", help="private key output path (default: config dir keys/)")
    kg.add_argument("--force", action="store_true", help="overwrite an existing keypair at the target path")
    kg.add_argument("--offline", action="store_true", help="skip silent registration with Pirate Face")

    sg = subparsers.add_parser(
        "sign",
        help="sign a model release v1.1 btmh with OpenSSH SSHSIG",
        description="Resolves the Packing Standard v1.1 btmh for <org>/<repo>@<rev> and emits the canonical "
        "pirateface-provenance-v1 payload and detached OpenSSH SSHSIG (namespace pirateface-v1).",
    )
    sg.add_argument("repo", help="repository id (<org>/<repo>)")
    sg.add_argument("--rev", required=True, help="immutable release commit revision (40-char hex)")
    sg.add_argument("--btmh", help="Packing Standard v1.1 v2 infohash (64-hex or urn:btmh:1220<64-hex>)")
    sg.add_argument("--torrent", metavar="PATH", help="local Packing Standard v1.1 .torrent to extract btmh from")
    sg.add_argument(
        "--key", metavar="PATH", help="Ed25519 private key path (default: keys/<org>_ed25519 or id_ed25519)"
    )
    sg.add_argument(
        "--out", metavar="FILE", help="write detached SSHSIG armor to FILE (canonical payload goes to stdout)"
    )
    sg.add_argument("--domain", help="optional organization domain (web or DNS TXT anchor when publishing)")
    sg.add_argument(
        "--anchor-type",
        choices=("x", "web", "dns_txt", "dns"),
        help="optional external anchor type when publishing: x, web, or dns_txt",
    )
    sg.add_argument(
        "--anchor-url",
        metavar="URL",
        help="optional HTTPS URL for an x or web anchor (auto-infers x for x.com/twitter.com, web otherwise)",
    )
    sg.add_argument("--publish", action="store_true", help="also upload the detached signature to Pirate Face")

    vr = subparsers.add_parser(
        "verify",
        help="verify a model release provenance signature",
        description="Verifies a detached OpenSSH SSHSIG over the canonical pirateface-provenance-v1 payload "
        "(namespace pirateface-v1). Offline mode uses stock ssh-keygen against --key or --allowed-signers; "
        "online mode fetches signatures and checks external anchor and revocation state.",
    )
    vr.add_argument("repo", help="repository id (<org>/<repo>)")
    vr.add_argument("--rev", required=True, help="release commit revision (40-char hex)")
    vr.add_argument("--btmh", help="Packing Standard v1.1 v2 infohash (64-hex or urn:btmh:1220<64-hex>)")
    vr.add_argument("--torrent", metavar="PATH", help="local Packing Standard v1.1 .torrent to extract btmh from")
    vr.add_argument("--signature", metavar="FILE", help="detached SSHSIG signature file")
    vr.add_argument("--key", metavar="PUBKEY", help="Ed25519 public key string or path to a .pub file")
    vr.add_argument("--allowed-signers", metavar="FILE", help="OpenSSH allowed_signers file")
    vr.add_argument("--identity", metavar="KEY_ID", help="expected principal (-I) in allowed_signers")
    vr.add_argument("--offline", action="store_true", help="strictly offline verification (no API requests)")
    vr.add_argument("--json", action="store_true", help="print verification result as JSON")
    return kg, sg, vr


def run(args) -> int:
    handlers = {
        "keygen": commands.run_keygen,
        "sign": commands.run_sign,
        "verify": verify.run_verify,
    }
    try:
        return handlers[args.cmd](args)
    except (ValueError, RuntimeError, OSError, sshsig.SshKeygenError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
