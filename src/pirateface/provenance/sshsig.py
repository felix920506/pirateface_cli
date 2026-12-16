"""OpenSSH SSHSIG Ed25519 key generation, signing, parsing, and verification.

Uses stock OpenSSH `ssh-keygen` for key generation, `-Y sign`, `-Y verify`, and
`-Y find-principals`, paired with a minimal SSHSIG wire parser to enforce Ed25519
and the `pirateface-v1` namespace with zero third-party dependencies.
"""

import base64
import binascii
import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pirateface.provenance.payload import NAMESPACE

KEY_TYPE = "ssh-ed25519"
_ARMOR_BEGIN = "-----BEGIN SSH SIGNATURE-----"
_ARMOR_END = "-----END SSH SIGNATURE-----"
_SSHSIG_MAGIC = b"SSHSIG"


class SshKeygenError(RuntimeError):
    """Raised when stock OpenSSH ssh-keygen is missing or rejects an operation."""


@dataclass(frozen=True)
class KeyPair:
    private_path: Path
    public_path: Path
    public_key: str
    fingerprint: str
    key_id: str
    allowed_signers: str


@dataclass(frozen=True)
class ParsedSignature:
    public_key: str
    fingerprint: str
    namespace: str


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    principal: str | None
    fingerprint: str | None
    public_key: str | None
    detail: str


def _ssh_keygen() -> str:
    exe = shutil.which("ssh-keygen")
    if not exe:
        raise SshKeygenError("OpenSSH ssh-keygen was not found on PATH; install OpenSSH to use pf keygen/sign/verify")
    return exe


def _read_ssh_string(buf: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise ValueError("truncated SSH wire field")
    (length,) = struct.unpack_from(">I", buf, offset)
    end = offset + 4 + length
    if end > len(buf):
        raise ValueError("truncated SSH wire payload")
    return buf[offset + 4 : end], end


def _validate_ed25519_blob(blob: bytes) -> None:
    key_type_bytes, offset = _read_ssh_string(blob, 0)
    if key_type_bytes != KEY_TYPE.encode("ascii"):
        raise ValueError(
            f"unsupported key type {key_type_bytes.decode('ascii', 'replace')!r}; only {KEY_TYPE} is allowed"
        )
    raw_key, offset = _read_ssh_string(blob, offset)
    if len(raw_key) != 32 or offset != len(blob):
        raise ValueError("malformed ssh-ed25519 public key blob")


def fingerprint_of(key_blob: bytes) -> str:
    """OpenSSH SHA256:<base64-no-pad> fingerprint of a public key wire blob."""
    digest = hashlib.sha256(key_blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def derive_key_id(key_blob: bytes) -> str:
    """Canonical key_id derived from public_key: its OpenSSH SHA256:<base64> fingerprint."""
    return fingerprint_of(key_blob)


def parse_public_key(text: str) -> tuple[str, bytes]:
    """Parse an OpenSSH Ed25519 public key line into (canonical 'ssh-ed25519 <b64>', raw blob)."""
    parts = (text or "").strip().split()
    if len(parts) < 2:
        raise ValueError("invalid OpenSSH public key: expected 'ssh-ed25519 <base64>'")
    if parts[0] != KEY_TYPE:
        raise ValueError(f"unsupported key type {parts[0]!r}: only {KEY_TYPE} is supported")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"invalid base64 in public key: {e}") from e
    _validate_ed25519_blob(blob)
    canonical = f"{KEY_TYPE} {base64.b64encode(blob).decode('ascii')}"
    return canonical, blob


def read_public_key_arg(value: str) -> str:
    """Read an Ed25519 public key from either an inline string or a file path."""
    stripped = (value or "").strip()
    if stripped.startswith(f"{KEY_TYPE} "):
        canonical, _ = parse_public_key(stripped)
        return canonical
    path = Path(stripped)
    if not path.is_file():
        raise ValueError(f"public key file not found: {value}")
    canonical, _ = parse_public_key(path.read_text(encoding="utf-8"))
    return canonical


def _validate_signer_token(value: str, label: str) -> str:
    if not value or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch == '"' for ch in value):
        raise ValueError(
            f"invalid {label} {value!r}: must not be empty or contain whitespace, control characters, or quotes"
        )
    return value


def format_allowed_signers(key_id: str, public_key: str, namespace: str = NAMESPACE) -> str:
    """Format a single OpenSSH allowed_signers line bound to the pirateface-v1 namespace."""
    principal = _validate_signer_token(key_id, "principal")
    clean_ns = _validate_signer_token(namespace, "namespace")
    canonical, _ = parse_public_key(public_key)
    return f'{principal} namespaces="{clean_ns}" {canonical}'


def parse_sshsig(armored: str) -> ParsedSignature:
    """Parse an ASCII-armored OpenSSH SSHSIG blob and enforce v1 + ssh-ed25519."""
    lines = [line.strip() for line in (armored or "").splitlines() if line.strip()]
    if len(lines) < 3 or lines[0] != _ARMOR_BEGIN or lines[-1] != _ARMOR_END:
        raise ValueError("invalid SSHSIG armor: expected BEGIN/END SSH SIGNATURE block")
    try:
        raw = base64.b64decode("".join(lines[1:-1]), validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"invalid base64 in SSHSIG: {e}") from e
    if not raw.startswith(_SSHSIG_MAGIC) or len(raw) < len(_SSHSIG_MAGIC) + 4:
        raise ValueError("invalid SSHSIG magic preamble")
    offset = len(_SSHSIG_MAGIC)
    (version,) = struct.unpack_from(">I", raw, offset)
    offset += 4
    if version != 1:
        raise ValueError(f"unsupported SSHSIG version {version}; expected 1")
    pubkey_blob, offset = _read_ssh_string(raw, offset)
    _validate_ed25519_blob(pubkey_blob)
    ns_bytes, offset = _read_ssh_string(raw, offset)
    reserved, offset = _read_ssh_string(raw, offset)
    if reserved:
        raise ValueError("SSHSIG reserved field must be empty")
    hash_alg_bytes, offset = _read_ssh_string(raw, offset)
    _sig_blob, offset = _read_ssh_string(raw, offset)
    if offset != len(raw):
        raise ValueError("trailing bytes in SSHSIG blob")
    hash_alg = hash_alg_bytes.decode("ascii", "replace")
    if hash_alg not in ("sha512", "sha256"):
        raise ValueError(f"unsupported SSHSIG hash algorithm {hash_alg!r}")
    namespace = ns_bytes.decode("utf-8", "replace")
    canonical_pub = f"{KEY_TYPE} {base64.b64encode(pubkey_blob).decode('ascii')}"
    return ParsedSignature(
        public_key=canonical_pub,
        fingerprint=fingerprint_of(pubkey_blob),
        namespace=namespace,
    )


def _config_keys_dir() -> Path:
    base = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / "pirateface" / "keys"


def default_key_path(org: str | None = None) -> Path:
    """Default local signing key path under the Pirate Face config directory."""
    filename = f"{org}_ed25519" if org else "id_ed25519"
    return _config_keys_dir() / filename


def resolve_signing_key(key_arg: str | None, org: str) -> Path:
    """Resolve the signing private key path from --key or the default keys directory."""
    if key_arg:
        path = Path(key_arg).expanduser()
        if not path.is_file():
            raise ValueError(f"signing key not found: {path}")
        return path
    for candidate in (default_key_path(org), default_key_path(None)):
        if candidate.is_file():
            return candidate
    raise ValueError(
        f"no signing key found (checked {default_key_path(org)} and {default_key_path(None)}); "
        "run `pf keygen` or pass --key <path>"
    )


def generate_keypair(private_path: Path, *, org: str | None = None, force: bool = False) -> KeyPair:
    """Generate a new Ed25519 keypair with stock ssh-keygen."""
    exe = _ssh_keygen()
    priv = Path(private_path).expanduser()
    pub = priv.with_name(priv.name + ".pub")
    if (priv.exists() or pub.exists()) and not force:
        raise ValueError(f"key file already exists at {priv}; pass --force to overwrite or --out <path>")
    priv.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        priv.parent.chmod(0o700)
    if force:
        priv.unlink(missing_ok=True)
        pub.unlink(missing_ok=True)
    comment = f"pirateface:{org}" if org else "pirateface"
    proc = subprocess.run(
        [exe, "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(priv)],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise SshKeygenError(f"ssh-keygen failed: {err}")
    if os.name != "nt":
        priv.chmod(0o600)
    pub_text = pub.read_text(encoding="utf-8")
    canonical_pub, blob = parse_public_key(pub_text)
    fp = fingerprint_of(blob)
    key_id = derive_key_id(blob)
    principal = org or key_id
    return KeyPair(
        private_path=priv,
        public_path=pub,
        public_key=canonical_pub,
        fingerprint=fp,
        key_id=key_id,
        allowed_signers=format_allowed_signers(principal, canonical_pub),
    )


def sign_payload(private_path: Path, payload: bytes, *, namespace: str = NAMESPACE) -> str:
    """Create a detached OpenSSH SSHSIG over raw payload bytes."""
    exe = _ssh_keygen()
    priv = Path(private_path).expanduser()
    if not priv.is_file():
        raise ValueError(f"signing key not found: {priv}")
    proc = subprocess.run(
        [exe, "-Y", "sign", "-f", str(priv), "-n", namespace],
        input=payload,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise SshKeygenError(f"ssh-keygen -Y sign failed: {err}")
    armored = proc.stdout.decode("utf-8").replace("\r\n", "\n").strip() + "\n"
    parsed = parse_sshsig(armored)
    if parsed.namespace != namespace:
        raise SshKeygenError(f"unexpected SSHSIG namespace {parsed.namespace!r}")
    return armored


def verify_allowed_signers(
    payload: bytes,
    signature: str,
    allowed_signers_path: Path,
    *,
    identity: str | None = None,
    namespace: str = NAMESPACE,
) -> VerifyResult:
    """Verify a detached SSHSIG against an OpenSSH allowed_signers file."""
    exe = _ssh_keygen()
    as_path = Path(allowed_signers_path).expanduser()
    if not as_path.is_file():
        raise ValueError(f"allowed_signers file not found: {as_path}")
    try:
        parsed = parse_sshsig(signature)
    except ValueError as e:
        return VerifyResult(ok=False, principal=None, fingerprint=None, public_key=None, detail=str(e))
    if parsed.namespace != namespace:
        return VerifyResult(
            ok=False,
            principal=None,
            fingerprint=parsed.fingerprint,
            public_key=parsed.public_key,
            detail=f"signature namespace is {parsed.namespace!r}, expected {namespace!r}",
        )
    sig_bytes = signature.replace("\r\n", "\n").encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="pf-sshsig-") as tmpdir:
        sig_file = Path(tmpdir) / "payload.sig"
        sig_file.write_bytes(sig_bytes)
        if identity:
            principals = [identity]
        else:
            find = subprocess.run(
                [exe, "-Y", "find-principals", "-f", str(as_path), "-s", str(sig_file)],
                capture_output=True,
                check=False,
            )
            if find.returncode != 0:
                err = find.stderr.decode("utf-8", "replace").strip() or "no matching principal in allowed_signers"
                return VerifyResult(
                    ok=False,
                    principal=None,
                    fingerprint=parsed.fingerprint,
                    public_key=parsed.public_key,
                    detail=err,
                )
            principals = [line.strip() for line in find.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
            if not principals:
                return VerifyResult(
                    ok=False,
                    principal=None,
                    fingerprint=parsed.fingerprint,
                    public_key=parsed.public_key,
                    detail="no matching principal in allowed_signers",
                )
        last_err = "signature verification failed"
        for principal in principals:
            ver = subprocess.run(
                [exe, "-Y", "verify", "-f", str(as_path), "-I", principal, "-n", namespace, "-s", str(sig_file)],
                input=payload,
                capture_output=True,
                check=False,
            )
            if ver.returncode == 0:
                out = ver.stdout.decode("utf-8", "replace").strip()
                return VerifyResult(
                    ok=True,
                    principal=principal,
                    fingerprint=parsed.fingerprint,
                    public_key=parsed.public_key,
                    detail=out or f'Good "{namespace}" signature for {principal}',
                )
            err = ver.stderr.decode("utf-8", "replace").strip() or ver.stdout.decode("utf-8", "replace").strip()
            if err:
                last_err = err
        return VerifyResult(
            ok=False,
            principal=principals[0],
            fingerprint=parsed.fingerprint,
            public_key=parsed.public_key,
            detail=last_err,
        )


def verify_public_key(
    payload: bytes,
    signature: str,
    public_key: str,
    *,
    identity: str = "signer",
    namespace: str = NAMESPACE,
) -> VerifyResult:
    """Verify a detached SSHSIG against a single OpenSSH Ed25519 public key."""
    line = format_allowed_signers(identity, public_key, namespace=namespace) + "\n"
    with tempfile.TemporaryDirectory(prefix="pf-signers-") as tmpdir:
        as_path = Path(tmpdir) / "allowed_signers"
        as_path.write_bytes(line.encode("utf-8"))
        return verify_allowed_signers(payload, signature, as_path, identity=identity, namespace=namespace)
