"""Canonical signed payload and Packing Standard v1.1 btmh helpers for Labs Provenance v1."""

import re
import urllib.parse

import libtorrent as lt

from pirateface._internal.regex import COMMIT_ANY, REPO_STRICT

NAMESPACE = "pirateface-v1"
PAYLOAD_HEADER = "pirateface-provenance-v1"

_ORG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
_BTMH_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")


def normalize_org(org: str) -> str:
    """Validate an org namespace segment (no slashes or whitespace)."""
    value = (org or "").strip()
    if not _ORG_RE.fullmatch(value):
        raise ValueError(f"invalid org namespace {org!r}: use letters, digits, '.', '_' or '-'")
    return value


def normalize_repo(repo: str) -> str:
    """Validate <org>/<repo> while preserving canonical case."""
    value = (repo or "").strip()
    if not REPO_STRICT.fullmatch(value):
        raise ValueError(f"invalid repo {repo!r}: expected <org>/<repo>")
    return value


def normalize_rev(rev: str) -> str:
    """Validate an immutable 40-character hex Git commit SHA and normalize to lowercase."""
    value = (rev or "").strip()
    if not COMMIT_ANY.fullmatch(value):
        raise ValueError(
            f"invalid revision {rev!r}: must be a 40-character hex commit SHA (mutable refs are not allowed)"
        )
    return value.lower()


def normalize_btmh(btmh: str) -> str:
    """Normalize a v2 infohash to 64 lowercase hex characters.

    Accepts raw 64-hex, 1220-prefixed multihash hex, or urn:btmh:1220<64-hex>.
    """
    value = (btmh or "").strip()
    lower = value.lower()
    if lower.startswith("urn:btmh:"):
        value = value[len("urn:btmh:") :]
        lower = value.lower()
    if len(value) == 68 and lower.startswith("1220"):
        value = value[4:]
    if not _BTMH_HEX_RE.fullmatch(value):
        raise ValueError(f"invalid v1.1 btmh {btmh!r}: expected 64 hex characters (or urn:btmh:1220<64-hex>)")
    return value.lower()


def expected_v11_name(repo: str, rev: str) -> str | None:
    """Expected Packing Standard v1.1 info.name (<org>--<repo>@<commit_12>) for a 40-hex commit."""
    if not COMMIT_ANY.fullmatch(rev):
        return None
    org, name = repo.split("/", 1)
    return f"{org}--{name}@{rev[:12].lower()}"


def canonical_payload(repo: str, rev: str, btmh: str) -> bytes:
    """Deterministic UTF-8 LF-terminated payload defined by Labs Provenance Standard v1."""
    clean_repo = normalize_repo(repo)
    clean_rev = normalize_rev(rev)
    clean_btmh = normalize_btmh(btmh)
    text = f"{PAYLOAD_HEADER}\nrepo={clean_repo}\nrev={clean_rev}\nbtmh={clean_btmh}\n"
    return text.encode("utf-8")


def btmh_from_magnet(magnet: str) -> str | None:
    """Extract the 64-hex v2 btmh from a magnet:? URI, or None if absent."""
    if not isinstance(magnet, str) or not magnet.strip().lower().startswith("magnet:?"):
        return None
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(magnet.strip()).query)
    for xt in params.get("xt", []):
        if xt.lower().startswith("urn:btmh:1220"):
            try:
                return normalize_btmh(xt)
            except ValueError:
                continue
    return None


def btmh_from_torrent_bytes(data: bytes, *, repo: str | None = None, rev: str | None = None) -> str:
    """Extract the Packing Standard v1.1 v2 btmh from raw .torrent bytes.

    Refuses v1-only torrents and refuses v1.0 info.name when repo + 40-hex rev are given.
    """
    try:
        ti = lt.torrent_info(data)
    except RuntimeError as e:
        raise ValueError(f"could not parse .torrent metadata: {e}") from e
    hashes = ti.info_hashes()
    if not hashes.has_v2():
        raise ValueError("torrent has no v2 btmh (v1-only torrents cannot be signed)")
    if repo is not None and rev is not None:
        want = expected_v11_name(repo, rev)
        if not want:
            raise ValueError(f"cannot verify Packing Standard v1.1 info.name for non-40-hex revision {rev!r}")
        actual = ti.name()
        if actual != want:
            raise ValueError(
                f"torrent info.name is {actual!r}, expected Packing Standard v1.1 name {want!r} "
                "(only v1.1 btmh may be signed)"
            )
    return str(hashes.v2).lower()
