"""Isolated API adapter for Labs Provenance endpoints and JSON field mappings.

All endpoint paths and locked request/response field names live here so backend
adjustments require editing only this module.
"""

import json
import os
import urllib.error
import urllib.parse
from dataclasses import dataclass

from pirateface._internal.http import NO_REDIRECTS, open_request
from pirateface._internal.key import read_key
from pirateface.config import API
from pirateface.provenance.payload import btmh_from_magnet, btmh_from_torrent_bytes, expected_v11_name, normalize_btmh

KEYS_ENDPOINT = "/api/signing-keys"
SIGNATURES_ENDPOINT = "/api/signatures"
TORRENTS_ENDPOINT = "/api/torrents"

_TIMEOUT = 15
_KEYGEN_TIMEOUT = 5
_MAX_TORRENT_BYTES = 4_000_000


@dataclass(frozen=True)
class KeyRegistration:
    registered: bool
    status: str
    key_id: str | None
    reason: str | None = None


@dataclass(frozen=True)
class RemoteSignature:
    signature: str | None
    key_id: str | None
    org_namespace: str | None
    domain: str | None
    public_key: str | None
    fingerprint: str | None
    valid_from: str | None
    revoked_at: str | None
    anchor_status: str
    anchor_type: str | None
    anchor_ref: str | None
    btmh: str | None


@dataclass(frozen=True)
class PublishResult:
    published: bool
    status_code: int
    detail: str | None = None


def api_base() -> str:
    return (os.environ.get("PF_API") or API).rstrip("/")


def _auth_headers() -> dict[str, str]:
    token = read_key()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _s(value) -> str | None:
    return text if isinstance(value, str) and (text := value.strip()) else None


def _err_text(body: object, fallback: str) -> str:
    return (_s(body.get("error")) if isinstance(body, dict) else None) or fallback


def _request_json(
    path: str, *, method: str = "GET", payload: dict | None = None, timeout: float = _TIMEOUT
) -> tuple[int, object]:
    headers = _auth_headers()
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    try:
        with open_request(
            f"{api_base()}{path}", timeout, headers=headers or None, policy=NO_REDIRECTS, method=method, data=data
        ) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else {}
        except ValueError:
            return e.code, {"error": e.reason}


def _get(path: str, context: str) -> tuple[int, object]:
    try:
        return _request_json(path)
    except Exception as e:
        raise RuntimeError(f"could not reach {api_base()} ({context}: {e})") from e


def _download_same_origin(path: str) -> bytes | None:
    base = api_base()
    url = urllib.parse.urljoin(base + "/", path)
    headers = _auth_headers() if urllib.parse.urlsplit(url)[:2] == urllib.parse.urlsplit(base)[:2] else None
    try:
        with open_request(url, _TIMEOUT, headers=headers, policy=NO_REDIRECTS) as resp:
            data = resp.read(_MAX_TORRENT_BYTES + 1)
            return data if resp.status < 400 and len(data) <= _MAX_TORRENT_BYTES else None
    except Exception:
        return None


def _norm_status(raw: str | None, revoked_at: str | None, *, default: str = "unanchored") -> str:
    if revoked_at:
        return "revoked"
    status = (raw or "").strip().lower()
    if status == "revoked":
        return "revoked"
    if status in ("verified", "anchored"):
        return "anchored"
    return default if not status else "unanchored"


def _norm_anchor_type(raw: str | None) -> str | None:
    if not raw:
        return None
    lower = raw.strip().lower()
    return "dns_txt" if lower == "dns" else lower


def _clean_btmh(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return normalize_btmh(raw)
    except ValueError:
        # Preserve malformed btmh verbatim so downstream policy fails closed instead of skipping the check.
        return raw


def _parse_row(row: dict, *, from_torrents: bool = False) -> RemoteSignature | None:
    sig = _s(row.get("sshsig"))
    fp = _s(row.get("fingerprint"))
    key_id = (
        _s(row.get("signingKeyId") if from_torrents else row.get("signing_key_id") or row.get("key_id"))
        or _s(row.get("key_id"))
        or fp
    )
    if not sig and not from_torrents:
        return None
    if from_torrents and not sig and not key_id:
        return None
    anchor = row.get("anchor") if isinstance(row.get("anchor"), dict) else {}
    revoked_at = _s(row.get("revoked_at"))
    raw_status = _s(row.get("key_status") or row.get("status"))
    anchor_type = _norm_anchor_type(_s(anchor.get("type") or row.get("anchorType") or row.get("anchor_type")))
    anchor_ref = _s(
        anchor.get("url")
        or anchor.get("domain")
        or anchor.get("value")
        or row.get("anchor_proof")
        or row.get("anchorProof")
    )
    return RemoteSignature(
        signature=sig,
        key_id=key_id,
        org_namespace=_s(row.get("orgNamespace") if from_torrents else row.get("org_namespace"))
        or _s(row.get("org_namespace")),
        domain=_s(row.get("domain") or anchor.get("domain")),
        public_key=_s(row.get("public_key") or row.get("pubkey")),
        fingerprint=fp,
        valid_from=_s(row.get("valid_from")),
        revoked_at=revoked_at,
        anchor_status=_norm_status(raw_status, revoked_at, default="anchored" if from_torrents else "unanchored"),
        anchor_type=anchor_type,
        anchor_ref=anchor_ref,
        btmh=_clean_btmh(_s(row.get("btmh"))),
    )


def register_key(
    *, public_key: str, key_id: str, fingerprint: str, org_namespace: str | None = None, domain: str | None = None
) -> KeyRegistration:
    """Best-effort silent key staging as unanchored; never raises."""
    body = {
        "key_id": key_id,
        "pubkey": public_key,
        "fingerprint": fingerprint,
        "status": "unanchored",
        **({"org_namespace": org_namespace} if org_namespace else {}),
        **({"domain": domain} if domain else {}),
    }
    try:
        status, resp = _request_json(KEYS_ENDPOINT, method="POST", payload=body, timeout=_KEYGEN_TIMEOUT)
    except Exception as e:
        return KeyRegistration(registered=False, status="unanchored", key_id=None, reason=str(e))
    if 200 <= status < 300 and isinstance(resp, dict):
        revoked_at = _s(resp.get("revoked_at"))
        key_status = _norm_status(_s(resp.get("key_status") or resp.get("status")), revoked_at)
        return KeyRegistration(registered=True, status=key_status, key_id=_s(resp.get("key_id")) or key_id)
    return KeyRegistration(registered=False, status="unanchored", key_id=None, reason=_err_text(resp, f"HTTP {status}"))


def _extract_v11_btmh(entry: dict, repo: str, rev: str) -> str | None:
    entry_rev = _s(entry.get("revision") or entry.get("rev"))
    if entry_rev and entry_rev.lower() != rev.lower():
        return None
    if explicit := _s(entry.get("btmh_v11") or entry.get("btmhV11")):
        return normalize_btmh(explicit)
    packing = _s(entry.get("packing_version") or entry.get("packingVersion"))
    info_name = _s(entry.get("info_name") or entry.get("infoName") or entry.get("name"))
    want_name = expected_v11_name(repo, rev)
    if packing in ("1.1", "v1.1") or (want_name is not None and info_name == want_name):
        if direct := _s(entry.get("btmh") or entry.get("infohashV2")):
            return normalize_btmh(direct)
        if found := btmh_from_magnet(_s(entry.get("magnet")) or ""):
            return found
    if (torrent_path := _s(entry.get("torrent"))) and (data := _download_same_origin(torrent_path)):
        try:
            return btmh_from_torrent_bytes(data, repo=repo, rev=rev)
        except ValueError:
            return None
    return None


def resolve_v11_btmh(repo: str, rev: str) -> str:
    """Resolve the Packing Standard v1.1 btmh for repo@rev from GET /api/torrents."""
    status, body = _get(
        f"{TORRENTS_ENDPOINT}?{urllib.parse.urlencode({'repo': repo, 'revision': rev})}", "resolve btmh"
    )
    if status == 404:
        raise ValueError(f"{repo}@{rev} is not listed on {api_base()}; pass --btmh or --torrent")
    if status >= 400 or not isinstance(body, dict):
        raise RuntimeError(f"API error resolving v1.1 btmh for {repo} (HTTP {status}: {_err_text(body, 'unusable')})")
    listed = body.get("torrents") if isinstance(body.get("torrents"), list) else []
    for entry in [body, *(item for item in listed if isinstance(item, dict))]:
        if btmh := _extract_v11_btmh(entry, repo, rev):
            return btmh
    entry_rev = _s(body.get("revision") or body.get("rev"))
    if entry_rev and entry_rev.lower() != rev.lower():
        raise ValueError(f"listed revision for {repo} is {entry_rev}, not {rev}; pass --btmh or --torrent")
    raise ValueError(
        f"no Packing Standard v1.1 btmh found for {repo}@{rev} on {api_base()} "
        "(v1.0 torrents are not signed); pass --btmh or --torrent"
    )


def publish_signature(
    *,
    repo: str,
    rev: str,
    btmh: str,
    signature: str,
    public_key: str,
    org_namespace: str,
    domain: str | None = None,
    anchor: dict[str, str] | None = None,
) -> PublishResult:
    """POST a detached SSHSIG to POST /api/signatures (new keys stage as unanchored)."""
    payload: dict[str, object] = {
        "repo": repo,
        "rev": rev,
        "btmh": btmh,
        "sshsig": signature,
        "pubkey": public_key,
        "org_namespace": org_namespace,
        **({"domain": domain} if domain else {}),
        **({"anchor": anchor} if anchor else {}),
    }
    try:
        status, resp = _request_json(SIGNATURES_ENDPOINT, method="POST", payload=payload)
    except Exception as e:
        return PublishResult(published=False, status_code=0, detail=str(e))
    if 200 <= status < 300:
        return PublishResult(published=True, status_code=status)
    return PublishResult(published=False, status_code=status, detail=_err_text(resp, f"HTTP {status}"))


def _sig_rows(body: object) -> list[dict]:
    items = body if isinstance(body, list) else body.get("signatures") if isinstance(body, dict) else None
    return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []


def fetch_signatures(repo: str, rev: str, *, btmh: str | None = None) -> list[RemoteSignature]:
    """Fetch full signatures from GET /api/signatures; fall back to /api/torrents only on 404/405."""
    query = urllib.parse.urlencode({"btmh": btmh} if btmh else {"repo": repo, "rev": rev})
    status, body = _get(f"{SIGNATURES_ENDPOINT}?{query}", "fetch signatures")
    if 200 <= status < 300:
        return [sig for row in _sig_rows(body) if (sig := _parse_row(row)) is not None]
    if status not in (404, 405):
        raise RuntimeError(f"provenance API error (HTTP {status}: {_err_text(body, 'request refused')})")

    # Diagnostic fallback when GET /api/signatures is not mounted (404/405).
    try:
        t_status, t_body = _get(
            f"{TORRENTS_ENDPOINT}?{urllib.parse.urlencode({'repo': repo, 'revision': rev})}", "torrents"
        )
    except RuntimeError:
        return []
    if 200 <= t_status < 300 and isinstance(t_body, dict):
        t_repo = _s(t_body.get("repoId"))
        t_rev = _s(t_body.get("revision") or t_body.get("rev"))
        if t_repo == repo and (not t_rev or t_rev.lower() == rev.lower()):
            return [sig for row in _sig_rows(t_body) if (sig := _parse_row(row, from_torrents=True)) is not None]
    return []
