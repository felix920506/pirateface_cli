"""CLI implementations for pf keygen and pf sign."""

import sys
import urllib.parse
from pathlib import Path

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface.provenance import api, sshsig
from pirateface.provenance.payload import (
    btmh_from_torrent_bytes,
    canonical_payload,
    normalize_btmh,
    normalize_org,
    normalize_repo,
    normalize_rev,
)


def resolve_btmh(args, repo: str, rev: str, *, offline: bool) -> str:
    """Resolve Packing Standard v1.1 btmh from --btmh, --torrent, or the site API."""
    if args.btmh and args.torrent:
        raise ValueError("pass either --btmh or --torrent, not both")
    if args.btmh:
        return normalize_btmh(args.btmh)
    if args.torrent:
        torrent_path = Path(args.torrent).expanduser()
        if not torrent_path.is_file():
            raise ValueError(f"torrent file not found: {torrent_path}")
        return btmh_from_torrent_bytes(torrent_path.read_bytes(), repo=repo, rev=rev)
    if offline:
        raise ValueError("--offline requires --btmh or --torrent (no API lookup is allowed)")
    return api.resolve_v11_btmh(repo, rev)


def run_keygen(args) -> int:
    org = normalize_org(args.org) if args.org else None
    target = Path(args.out) if args.out else sshsig.default_key_path(org)
    kp = sshsig.generate_keypair(target, org=org, force=args.force)

    key_id = kp.key_id
    allowed_line = kp.allowed_signers
    if args.offline:
        status_label = "unanchored (local only, --offline)"
    else:
        reg = api.register_key(
            public_key=kp.public_key,
            key_id=kp.key_id,
            fingerprint=kp.fingerprint,
            org_namespace=org,
            domain=args.domain,
        )
        if reg.registered:
            if reg.key_id and reg.key_id != key_id:
                try:
                    allowed_line = sshsig.format_allowed_signers(org or reg.key_id, kp.public_key)
                    key_id = reg.key_id
                except ValueError:
                    pass
            status_label = f"{reg.status} (staged)" if reg.status == "unanchored" else reg.status
        else:
            status_label = f"unanchored (local only; registration skipped: {reg.reason})"

    ui.aligned(
        [
            ("key_id", key_id),
            ("private", str(kp.private_path)),
            ("public", str(kp.public_path)),
            ("fingerprint", kp.fingerprint),
            ("status", status_label),
            ("allowed_signers", allowed_line),
            (
                "anchor",
                (
                    f"publish {kp.public_key} or {kp.fingerprint} via X post (x), HTTPS page on your domain (web), "
                    "or DNS TXT on your domain (dns_txt); no Pirate Face branding required"
                ),
            ),
        ]
    )
    return 0


def _build_anchor(args) -> dict[str, str] | None:
    raw_type = "dns_txt" if args.anchor_type == "dns" else args.anchor_type
    url = args.anchor_url.strip() if args.anchor_url else None
    domain = args.domain.strip() if args.domain else None

    if raw_type is None:
        if url:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            raw_type = "x" if host in ("x.com", "www.x.com", "twitter.com", "www.twitter.com") else "web"
        elif domain:
            raw_type = "dns_txt"
        else:
            return None

    anchor: dict[str, str] = {"type": raw_type}
    if raw_type in ("x", "web"):
        if not url:
            raise ValueError(f"--anchor-type {raw_type} requires --anchor-url <https-url>")
        anchor["url"] = url
        if domain:
            anchor["domain"] = domain
    elif raw_type == "dns_txt":
        if not domain:
            raise ValueError("--anchor-type dns_txt requires --domain <domain>")
        anchor["domain"] = domain
    return anchor


def run_sign(args) -> int:
    repo = normalize_repo(args.repo)
    rev = normalize_rev(args.rev)
    btmh = resolve_btmh(args, repo, rev, offline=False)
    org = repo.split("/", 1)[0]
    key_path = sshsig.resolve_signing_key(args.key, org)
    payload_bytes = canonical_payload(repo, rev, btmh)
    signature = sshsig.sign_payload(key_path, payload_bytes)
    parsed = sshsig.parse_sshsig(signature)

    if args.out:
        out_path = Path(args.out).expanduser()
        write_bytes(out_path, signature.encode("utf-8"))
        sys.stdout.write(payload_bytes.decode("utf-8"))
        ui.aligned(
            [
                ("signature", str(out_path)),
                ("fingerprint", parsed.fingerprint),
                ("namespace", parsed.namespace),
                ("btmh", btmh),
            ],
            stream=sys.stderr,
        )
    else:
        sys.stdout.write(payload_bytes.decode("utf-8") + "\n" + signature)

    if args.publish:
        pub = api.publish_signature(
            repo=repo,
            rev=rev,
            btmh=btmh,
            signature=signature,
            public_key=parsed.public_key,
            org_namespace=org,
            domain=args.domain.strip() if args.domain else None,
            anchor=_build_anchor(args),
        )
        if not pub.published:
            print(f"error: failed to publish signature ({pub.detail})", file=sys.stderr)
            return 1
        print(f"published signature to {api.api_base()}{api.SIGNATURES_ENDPOINT}", file=sys.stderr)
    return 0
