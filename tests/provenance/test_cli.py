"""Public-boundary CLI tests for Labs Provenance v1 (pf keygen, pf sign, pf verify).

Exercises the real CLI entrypoint, real temporary Ed25519 keys, stock OpenSSH ssh-keygen,
real Packing Standard v1.1 torrents, and a local loopback HTTP server with zero mocks of
internal helpers.
"""

import base64
import http.server
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

from pirateface.seed import hybrid

REPO = "acme/Model-7B"
REV = "3ef64303abd0e81681d257437fc35d1ab0d49519"
BTMH_V11 = "d0ec013e7d72f63c5e181f81e1d0defffdb2a0343fb1d72621c678af412d0815"
BTMH_V10 = "9c770b7552f2467ec226a9ed9322bb1ef2cd80ca50268a5377634e11ef8bd4b9"


def _ssh_keygen_supports_sshsig() -> bool:
    exe = shutil.which("ssh-keygen")
    if not exe:
        return False
    with tempfile.TemporaryDirectory(prefix="pf-probe-") as tmpdir:
        key = Path(tmpdir) / "id_ed25519"
        gen = subprocess.run([exe, "-q", "-t", "ed25519", "-N", "", "-f", str(key)], capture_output=True, check=False)
        if gen.returncode != 0:
            return False
        sign = subprocess.run(
            [exe, "-Y", "sign", "-f", str(key), "-n", "pirateface-v1"],
            input=b"probe\n",
            capture_output=True,
            check=False,
        )
        return sign.returncode == 0


_HAS_SSHSIG = _ssh_keygen_supports_sshsig()


def _unused_local_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _run_pf(args: list[str], *, env_extra: dict[str, str], config_dir: Path) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["XDG_CONFIG_HOME"] = str(config_dir)
    env["APPDATA"] = str(config_dir)
    env["PF_NO_STAR_HINT"] = "1"
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", "import sys; from pirateface.cli import main; sys.exit(main())", *args],
        capture_output=True,
        env=env,
        check=False,
    )


def _extract_field(stdout_text: str, label: str) -> str:
    prefix = f"{label} "
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped[len(prefix) :].strip()
    raise AssertionError(f"label {label!r} not found in output:\n{stdout_text}")


class _LocalApiServer:
    """Minimal loopback HTTP server serving programmable provenance/torrent API responses."""

    def __init__(self, handler_fn):
        self.requests: list[dict] = []
        self._handler_fn = handler_fn

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _dispatch(self, method: str):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                req = {"method": method, "path": parsed.path, "query": query, "body": body}
                outer.requests.append(req)
                status, resp = outer._handler_fn(req)
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

            def log_message(self, format, *args):
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@unittest.skipUnless(_HAS_SSHSIG, "stock OpenSSH ssh-keygen -Y sign/verify is required")
class ProvenanceCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="pf-prov-test-")
        self.root = Path(self._tmp.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _pf(self, *args: str, api_url: str | None = None) -> subprocess.CompletedProcess[bytes]:
        extra = {"PF_API": api_url} if api_url else {"PF_API": _unused_local_url()}
        return _run_pf(list(args), env_extra=extra, config_dir=self.config_dir)

    def test_keygen_succeeds_when_server_unreachable_and_protects_existing_key(self):
        key_path = self.root / "acme_ed25519"
        proc = self._pf("keygen", "--org", "acme", "--out", str(key_path))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8")

        self.assertTrue(key_path.is_file())
        self.assertTrue(key_path.with_name(key_path.name + ".pub").is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)

        fp = _extract_field(out, "fingerprint")
        as_line = _extract_field(out, "allowed_signers")
        status = _extract_field(out, "status")
        self.assertTrue(fp.startswith("SHA256:"))
        self.assertIn('namespaces="pirateface-v1" ssh-ed25519 ', as_line)
        self.assertIn("unanchored", status.lower())

        # Second invocation without --force must not overwrite existing key.
        again = self._pf("keygen", "--org", "acme", "--out", str(key_path), "--offline")
        self.assertNotEqual(again.returncode, 0)

        # --force replaces cleanly.
        forced = self._pf("keygen", "--org", "acme", "--out", str(key_path), "--force", "--offline")
        self.assertEqual(forced.returncode, 0, forced.stderr.decode("utf-8", "replace"))

    def test_keygen_stages_unanchored_key_when_api_reachable(self):
        def handle(req):
            if req["method"] == "POST" and req["path"] == "/api/signing-keys":
                return 201, {"key_id": "acme/srv-01", "status": "unanchored"}
            return 404, {"error": "not found"}

        with _LocalApiServer(handle) as srv:
            key_path = self.root / "staged_ed25519"
            proc = self._pf("keygen", "--org", "acme", "--out", str(key_path), api_url=srv.url)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            out = proc.stdout.decode("utf-8")

            self.assertEqual(_extract_field(out, "key_id"), "acme/srv-01")
            self.assertIn("unanchored", _extract_field(out, "status").lower())
            self.assertTrue(_extract_field(out, "allowed_signers").startswith('acme namespaces="pirateface-v1"'))
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.requests[0]["body"]["org_namespace"], "acme")
            self.assertEqual(srv.requests[0]["body"]["status"], "unanchored")
            self.assertTrue(srv.requests[0]["body"]["pubkey"].startswith("ssh-ed25519 "))

        # Hostile server returning whitespace/newline in key_id must not inject into allowed_signers.
        def hostile_handle(req):
            if req["method"] == "POST" and req["path"] == "/api/signing-keys":
                return 201, {"key_id": 'bad\nevil namespaces="pirateface-v1"', "status": "unanchored"}
            return 404, {"error": "not found"}

        with _LocalApiServer(hostile_handle) as srv:
            key_path = self.root / "hostile_ed25519"
            proc = self._pf("keygen", "--out", str(key_path), api_url=srv.url)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            out = proc.stdout.decode("utf-8")
            self.assertTrue(_extract_field(out, "key_id").startswith("SHA256:"))
            self.assertNotIn("evil", out)

    def test_sign_and_verify_offline_interop_with_stock_ssh_keygen(self):
        key_path = self.root / "lab_ed25519"
        kg = self._pf("keygen", "--org", "acme", "--out", str(key_path), "--offline")
        self.assertEqual(kg.returncode, 0, kg.stderr.decode("utf-8", "replace"))
        kg_out = kg.stdout.decode("utf-8")
        key_id = _extract_field(kg_out, "key_id")
        self.assertTrue(key_id.startswith("SHA256:"))
        as_line = _extract_field(kg_out, "allowed_signers")
        self.assertTrue(as_line.startswith('acme namespaces="pirateface-v1" ssh-ed25519 '))
        allowed_signers = self.root / "allowed_signers"
        allowed_signers.write_text(as_line + "\n", encoding="utf-8")

        sig_path = self.root / "release.sig"
        signed = self._pf(
            "sign",
            REPO,
            "--rev",
            REV.upper(),
            "--btmh",
            f"urn:btmh:1220{BTMH_V11.upper()}",
            "--key",
            str(key_path),
            "--out",
            str(sig_path),
        )
        self.assertEqual(signed.returncode, 0, signed.stderr.decode("utf-8", "replace"))
        expected_payload = f"pirateface-provenance-v1\nrepo={REPO}\nrev={REV}\nbtmh={BTMH_V11}\n".encode()
        self.assertEqual(signed.stdout.replace(b"\r\n", b"\n"), expected_payload)
        self.assertTrue(sig_path.read_text(encoding="utf-8").startswith("-----BEGIN SSH SIGNATURE-----"))

        # Without --out, pf sign emits both canonical payload and detached SSHSIG on stdout.
        stdout_signed = self._pf(
            "sign",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--key",
            str(key_path),
        )
        self.assertEqual(stdout_signed.returncode, 0, stdout_signed.stderr.decode("utf-8", "replace"))
        stdout_text = stdout_signed.stdout.decode("utf-8").replace("\r\n", "\n")
        self.assertTrue(stdout_text.startswith(expected_payload.decode("utf-8") + "\n-----BEGIN SSH SIGNATURE-----\n"))
        self.assertTrue(stdout_text.strip().endswith("-----END SSH SIGNATURE-----"))

        # Verify directly with stock OpenSSH ssh-keygen -Y verify -I <org_namespace> (zero Pirate Face code).
        stock = subprocess.run(
            [
                "ssh-keygen",
                "-Y",
                "verify",
                "-f",
                str(allowed_signers),
                "-I",
                "acme",
                "-n",
                "pirateface-v1",
                "-s",
                str(sig_path),
            ],
            input=expected_payload,
            capture_output=True,
            check=False,
        )
        self.assertEqual(stock.returncode, 0, stock.stderr.decode("utf-8", "replace"))

        # Verify via pf verify --offline with --allowed-signers, --key file, and inline --key string.
        ver_as = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(sig_path),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
            "--json",
        )
        self.assertEqual(ver_as.returncode, 0, ver_as.stderr.decode("utf-8", "replace"))
        report = json.loads(ver_as.stdout.decode("utf-8"))
        self.assertTrue(report["verified"])
        self.assertEqual(report["mode"], "offline")
        self.assertEqual(report["anchor_status"], "not_checked")
        self.assertEqual(report["principal"], "acme")

        pub_path = key_path.with_name(key_path.name + ".pub")
        ver_key_file = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(sig_path),
            "--key",
            str(pub_path),
            "--offline",
        )
        self.assertEqual(ver_key_file.returncode, 0, ver_key_file.stderr.decode("utf-8", "replace"))

        ver_key_inline = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(sig_path),
            "--key",
            pub_path.read_text(encoding="utf-8").strip(),
            "--offline",
        )
        self.assertEqual(ver_key_inline.returncode, 0, ver_key_inline.stderr.decode("utf-8", "replace"))

        # Tampered btmh must fail verification.
        bad = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V10,
            "--signature",
            str(sig_path),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
        )
        self.assertNotEqual(bad.returncode, 0)

        # Signature made in a different SSHSIG namespace must fail verification.
        wrong_ns = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(key_path), "-n", "git"],
            input=expected_payload,
            capture_output=True,
            check=True,
        )
        wrong_sig = self.root / "wrong_ns.sig"
        wrong_sig.write_bytes(wrong_ns.stdout)
        ver_wrong_ns = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(wrong_sig),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
        )
        self.assertNotEqual(ver_wrong_ns.returncode, 0)

        # Non-empty SSHSIG reserved field must be rejected locally (matches backend + PROTOCOL.sshsig).
        sig_lines = [line.strip() for line in sig_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        raw = base64.b64decode("".join(sig_lines[1:-1]))
        off = 10  # b"SSHSIG" + uint32 version
        parts = []
        for _ in range(5):
            (ln,) = struct.unpack_from(">I", raw, off)
            parts.append(raw[off + 4 : off + 4 + ln])
            off += 4 + ln
        parts[2] = b"non-empty-reserved"
        repacked = raw[:10] + b"".join(struct.pack(">I", len(p)) + p for p in parts)
        bad_reserved_sig = self.root / "bad_reserved.sig"
        bad_reserved_sig.write_text(
            "-----BEGIN SSH SIGNATURE-----\n"
            + base64.b64encode(repacked).decode("ascii")
            + "\n-----END SSH SIGNATURE-----\n",
            encoding="utf-8",
        )
        ver_reserved = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(bad_reserved_sig),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
        )
        self.assertNotEqual(ver_reserved.returncode, 0)

    def test_verify_offline_accepts_signature_created_by_stock_ssh_keygen_and_blocks_cross_org(self):
        key_path = self.root / "stock_ed25519"
        evil_key = self.root / "evil_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)], check=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(evil_key)], check=True)
        pub_parts = key_path.with_name(key_path.name + ".pub").read_text(encoding="utf-8").strip().split()
        evil_parts = evil_key.with_name(evil_key.name + ".pub").read_text(encoding="utf-8").strip().split()
        allowed_signers = self.root / "stock_allowed_signers"
        allowed_signers.write_text(
            f'acme namespaces="pirateface-v1" {pub_parts[0]} {pub_parts[1]}\n'
            f'evilorg namespaces="pirateface-v1" {evil_parts[0]} {evil_parts[1]}\n',
            encoding="utf-8",
        )

        payload = f"pirateface-provenance-v1\nrepo={REPO}\nrev={REV}\nbtmh={BTMH_V11}\n".encode()
        signed = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(key_path), "-n", "pirateface-v1"],
            input=payload,
            capture_output=True,
            check=True,
        )
        sig_path = self.root / "stock.sig"
        sig_path.write_bytes(signed.stdout)

        ver = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(sig_path),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
        )
        self.assertEqual(ver.returncode, 0, ver.stderr.decode("utf-8", "replace"))

        # Multi-org allowed_signers must reject a signature from another org when --identity is omitted.
        evil_signed = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", str(evil_key), "-n", "pirateface-v1"],
            input=payload,
            capture_output=True,
            check=True,
        )
        evil_sig = self.root / "evil.sig"
        evil_sig.write_bytes(evil_signed.stdout)
        cross_org = self._pf(
            "verify",
            REPO,
            "--rev",
            REV,
            "--btmh",
            BTMH_V11,
            "--signature",
            str(evil_sig),
            "--allowed-signers",
            str(allowed_signers),
            "--offline",
        )
        self.assertNotEqual(cross_org.returncode, 0)

    def test_sign_from_local_torrent_enforces_v11_info_name(self):
        model_dir = self.root / "weights"
        model_dir.mkdir()
        (model_dir / "config.json").write_bytes(b'{"hidden_size": 64}\n')
        (model_dir / "weights.bin").write_bytes(b"x" * 20_000)

        v11_name = f"acme--Model-7B@{REV[:12]}"
        file_paths = [["config.json"], ["weights.bin"]]
        plen = hybrid.piece_length(20_020)
        trackers = ["http://tracker.example/announce"]
        v11_bytes, _v1_hash, v11_btmh = hybrid.build_from(
            v11_name, hybrid.from_folder(model_dir, file_paths), trackers, plen
        )
        v11_path = self.root / "v11.torrent"
        v11_path.write_bytes(v11_bytes)

        v10_bytes, _v10_v1, _v10_v2 = hybrid.build_from(
            "Model-7B", hybrid.from_folder(model_dir, file_paths), trackers, plen
        )
        v10_path = self.root / "v10.torrent"
        v10_path.write_bytes(v10_bytes)

        key_path = self.root / "torrent_ed25519"
        self.assertEqual(self._pf("keygen", "--org", "acme", "--out", str(key_path), "--offline").returncode, 0)

        # v1.1 torrent succeeds and signs its exact v2 btmh.
        sig_path = self.root / "v11.sig"
        ok = self._pf(
            "sign", REPO, "--rev", REV, "--torrent", str(v11_path), "--key", str(key_path), "--out", str(sig_path)
        )
        self.assertEqual(ok.returncode, 0, ok.stderr.decode("utf-8", "replace"))
        self.assertIn(f"btmh={v11_btmh}\n", ok.stdout.decode("utf-8").replace("\r\n", "\n"))

        # v1.0 torrent must be refused.
        refused = self._pf("sign", REPO, "--rev", REV, "--torrent", str(v10_path), "--key", str(key_path))
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("v1.1", refused.stderr.decode("utf-8", "replace"))

        # Mutable refs (e.g. main) and short SHAs must be rejected (never bypass v1.1 check).
        for bad_rev in ("main", REV[:12]):
            bad = self._pf("sign", REPO, "--rev", bad_rev, "--torrent", str(v10_path), "--key", str(key_path))
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("40-character hex", bad.stderr.decode("utf-8", "replace"))

    def test_sign_resolves_v11_btmh_over_v10_active_swarm_and_publishes(self):
        key_path = self.root / "api_sign_ed25519"
        self.assertEqual(self._pf("keygen", "--org", "acme", "--out", str(key_path), "--offline").returncode, 0)

        def handle(req):
            if req["method"] == "GET" and req["path"] == "/api/torrents":
                return 200, {
                    "repoId": REPO,
                    "revision": REV,
                    "packing_version": "1.0",
                    "btmh": BTMH_V10,
                    "btmh_v11": BTMH_V11,
                }
            if req["method"] == "POST" and req["path"] == "/api/signatures":
                return 201, {"ok": True}
            return 404, {"error": "not found"}

        with _LocalApiServer(handle) as srv:
            sig_path = self.root / "api.sig"
            proc = self._pf(
                "sign",
                REPO,
                "--rev",
                REV,
                "--key",
                str(key_path),
                "--out",
                str(sig_path),
                "--domain",
                "acme.ai",
                "--publish",
                api_url=srv.url,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertIn(f"btmh={BTMH_V11}\n", proc.stdout.decode("utf-8").replace("\r\n", "\n"))
            post_reqs = [r for r in srv.requests if r["method"] == "POST" and r["path"] == "/api/signatures"]
            self.assertEqual(len(post_reqs), 1)
            body = post_reqs[0]["body"]
            self.assertEqual(body["repo"], REPO)
            self.assertEqual(body["rev"], REV)
            self.assertEqual(body["btmh"], BTMH_V11)
            self.assertEqual(body["org_namespace"], "acme")
            self.assertEqual(body["domain"], "acme.ai")
            self.assertTrue(body["pubkey"].startswith("ssh-ed25519 "))
            self.assertTrue(body["sshsig"].startswith("-----BEGIN SSH SIGNATURE-----"))
            self.assertEqual(body["anchor"], {"type": "dns_txt", "domain": "acme.ai"})

            # Neutral web anchor auto-inferred from any non-X HTTPS URL on the lab's domain.
            web_proc = self._pf(
                "sign",
                REPO,
                "--rev",
                REV,
                "--btmh",
                BTMH_V11,
                "--key",
                str(key_path),
                "--anchor-url",
                "https://acme.ai/.well-known/signing-keys.txt",
                "--publish",
                api_url=srv.url,
            )
            self.assertEqual(web_proc.returncode, 0, web_proc.stderr.decode("utf-8", "replace"))
            post_reqs = [r for r in srv.requests if r["method"] == "POST" and r["path"] == "/api/signatures"]
            self.assertEqual(
                post_reqs[-1]["body"]["anchor"],
                {"type": "web", "url": "https://acme.ai/.well-known/signing-keys.txt"},
            )

    def test_verify_online_anchor_unanchored_revoked_and_mismatch_semantics(self):
        key_a = self.root / "key_a_ed25519"
        key_b = self.root / "key_b_ed25519"
        kg_a = self._pf("keygen", "--org", "acme", "--out", str(key_a), "--offline")
        self.assertEqual(kg_a.returncode, 0)
        fp_a = _extract_field(kg_a.stdout.decode("utf-8"), "fingerprint")
        self.assertEqual(self._pf("keygen", "--org", "other", "--out", str(key_b), "--offline").returncode, 0)

        pub_a = key_a.with_name(key_a.name + ".pub").read_text(encoding="utf-8").strip()
        pub_b = key_b.with_name(key_b.name + ".pub").read_text(encoding="utf-8").strip()
        sig_a_path = self.root / "sig_a.sig"
        self.assertEqual(
            self._pf(
                "sign", REPO, "--rev", REV, "--btmh", BTMH_V11, "--key", str(key_a), "--out", str(sig_a_path)
            ).returncode,
            0,
        )
        sig_a = sig_a_path.read_text(encoding="utf-8")

        state: dict[str, object] = {"signatures": [], "torrents_signatures": [], "sig_get_status": 200}

        def handle(req):
            if req["method"] == "GET" and req["path"] == "/api/torrents":
                return 200, {
                    "repoId": REPO,
                    "revision": REV,
                    "btmh_v11": BTMH_V11,
                    "signatures": state["torrents_signatures"],
                }
            if req["method"] == "GET" and req["path"] == "/api/signatures":
                if state["sig_get_status"] != 200:
                    return state["sig_get_status"], {"error": "method not allowed"}
                return 200, {"signatures": state["signatures"]}
            return 404, {"error": "not found"}

        with _LocalApiServer(handle) as srv:
            # 1. Exact backend SignatureWire shape (public_key, anchor_proof, signing_key_id, fingerprint) -> exit 0.
            state["sig_get_status"] = 200
            state["signatures"] = [
                {
                    "signing_key_id": "sk-1",
                    "fingerprint": fp_a,
                    "org_namespace": "acme",
                    "domain": "acme.ai",
                    "public_key": pub_a,
                    "valid_from": "2026-01-01T00:00:00Z",
                    "revoked_at": None,
                    "key_status": "verified",
                    "anchor_type": "web",
                    "anchor_proof": "https://acme.ai/security",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            verified_sig = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertEqual(verified_sig.returncode, 0, verified_sig.stderr.decode("utf-8", "replace"))
            sig_data = json.loads(verified_sig.stdout.decode("utf-8"))
            self.assertTrue(sig_data["verified"])
            self.assertEqual(sig_data["status"], "anchored")
            self.assertEqual(sig_data["signatures"][0]["key_id"], "sk-1")
            self.assertEqual(sig_data["signatures"][0]["anchor_type"], "web")
            self.assertEqual(sig_data["signatures"][0]["anchor_ref"], "https://acme.ai/security")
            get_sig_reqs = [r for r in srv.requests if r["method"] == "GET" and r["path"] == "/api/signatures"]
            self.assertEqual(get_sig_reqs[-1]["query"].get("btmh"), [BTMH_V11])

            # 1a. Online verify with local --signature resolves verified key via GET /api/signatures (not /api/signing-keys).
            local_verified = self._pf(
                "verify",
                REPO,
                "--rev",
                REV,
                "--btmh",
                BTMH_V11,
                "--signature",
                str(sig_a_path),
                "--json",
                api_url=srv.url,
            )
            self.assertEqual(local_verified.returncode, 0, local_verified.stderr.decode("utf-8", "replace"))
            self.assertTrue(json.loads(local_verified.stdout.decode("utf-8"))["verified"])
            self.assertFalse(any(r["path"] == "/api/signing-keys" for r in srv.requests))

            # 1b. Summary-only /api/torrents fallback (405 on GET /api/signatures) MUST fail closed (unverifiable_summary).
            state["sig_get_status"] = 405
            state["torrents_signatures"] = [
                {
                    "signingKeyId": "key-42",
                    "orgNamespace": "acme",
                    "domain": "acme.ai",
                    "fingerprint": fp_a,
                    "anchorType": "web",
                    "anchorProof": "https://acme.ai/security",
                    "btmh": BTMH_V11,
                    "signedAt": "2026-12-16T00:00:00Z",
                }
            ]
            summary_json = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(summary_json.returncode, 0)
            s_data = json.loads(summary_json.stdout.decode("utf-8"))
            self.assertFalse(s_data["verified"])
            self.assertEqual(s_data["status"], "unverifiable_summary")
            self.assertIsNone(s_data["signatures"][0]["signature_valid"])

            summary_text = self._pf("verify", REPO, "--rev", REV, api_url=srv.url)
            self.assertNotEqual(summary_text.returncode, 0)
            self.assertIn("UNVERIFIED (server summary only", summary_text.stdout.decode("utf-8"))

            # 1c. 200 {"signatures": []} on GET /api/signatures MUST NOT fall back to /api/torrents.
            state["sig_get_status"] = 200
            state["signatures"] = []
            empty_200 = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(empty_200.returncode, 0)
            self.assertEqual(json.loads(empty_200.stdout.decode("utf-8"))["status"], "unsigned")
            state["torrents_signatures"] = []

            # 1d. Local --signature with no matching server key reports UNANCHORED (exit 1).
            local_unanchored = self._pf(
                "verify", REPO, "--rev", REV, "--btmh", BTMH_V11, "--signature", str(sig_a_path), api_url=srv.url
            )
            self.assertNotEqual(local_unanchored.returncode, 0)
            self.assertIn("UNANCHORED", local_unanchored.stdout.decode("utf-8"))

            # 2. Unanchored (key_status='unanchored') -> clearly flagged, never reported as anchored (exit 1).
            state["signatures"] = [
                {
                    "signing_key_id": "sk-unanchored",
                    "org_namespace": "acme",
                    "public_key": pub_a,
                    "valid_from": "2026-01-01T00:00:00Z",
                    "revoked_at": None,
                    "key_status": "unanchored",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            unanchored_json = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(unanchored_json.returncode, 0)
            u_data = json.loads(unanchored_json.stdout.decode("utf-8"))
            self.assertFalse(u_data["verified"])
            self.assertEqual(u_data["status"], "unanchored")
            self.assertTrue(u_data["signatures"][0]["signature_valid"])
            self.assertEqual(u_data["signatures"][0]["anchor_status"], "unanchored")

            unanchored_text = self._pf("verify", REPO, "--rev", REV, api_url=srv.url)
            self.assertNotEqual(unanchored_text.returncode, 0)
            text_out = unanchored_text.stdout.decode("utf-8")
            self.assertIn("UNANCHORED", text_out)
            self.assertNotIn("VERIFIED", text_out)

            # 3. Revoked key (key_status='revoked' + revoked_at) -> fails and reports revocation timestamp.
            state["signatures"] = [
                {
                    "signing_key_id": "sk-revoked",
                    "org_namespace": "acme",
                    "public_key": pub_a,
                    "valid_from": "2026-01-01T00:00:00Z",
                    "revoked_at": "2026-12-16T01:00:00Z",
                    "key_status": "revoked",
                    "anchor_type": "dns_txt",
                    "anchor_proof": "acme.ai",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            revoked = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(revoked.returncode, 0)
            r_data = json.loads(revoked.stdout.decode("utf-8"))
            self.assertFalse(r_data["verified"])
            self.assertEqual(r_data["status"], "revoked")
            self.assertEqual(r_data["signatures"][0]["revoked_at"], "2026-12-16T01:00:00Z")

            # 4. Org mismatch -> verified key for another org must not verify acme/Model-7B.
            state["signatures"] = [
                {
                    "signing_key_id": "sk-other",
                    "org_namespace": "other",
                    "public_key": pub_a,
                    "key_status": "verified",
                    "anchor_type": "x",
                    "anchor_proof": "https://x.com/other/status/1",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            mismatch = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertEqual(json.loads(mismatch.stdout.decode("utf-8"))["status"], "org_mismatch")

            # 5. API key substitution (record claims public_key=pub_b while sshsig was made by key_a) -> rejected.
            state["signatures"] = [
                {
                    "signing_key_id": "sk-spoofed",
                    "org_namespace": "acme",
                    "public_key": pub_b,
                    "key_status": "verified",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            spoofed = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(spoofed.returncode, 0)
            self.assertEqual(json.loads(spoofed.stdout.decode("utf-8"))["status"], "key_mismatch")

            # 5b. Missing public_key on GET /api/signatures row must fail closed (never self-verify).
            state["signatures"] = [
                {
                    "signing_key_id": "sk-nopub",
                    "fingerprint": fp_a,
                    "org_namespace": "acme",
                    "key_status": "verified",
                    "btmh": BTMH_V11,
                    "sshsig": sig_a,
                }
            ]
            missing_pub = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
            self.assertNotEqual(missing_pub.returncode, 0)
            self.assertEqual(json.loads(missing_pub.stdout.decode("utf-8"))["status"], "invalid")

            # 5c. Fingerprint mismatch, missing org_namespace, malformed btmh, and unparseable valid_from all fail closed.
            for label, row in [
                (
                    "fp_mismatch",
                    {
                        "signing_key_id": "sk-fp",
                        "fingerprint": "SHA256:wrong",
                        "org_namespace": "acme",
                        "public_key": pub_a,
                        "key_status": "verified",
                        "btmh": BTMH_V11,
                        "sshsig": sig_a,
                    },
                ),
                (
                    "missing_org",
                    {
                        "signing_key_id": "sk-noorg",
                        "public_key": pub_a,
                        "key_status": "verified",
                        "btmh": BTMH_V11,
                        "sshsig": sig_a,
                    },
                ),
                (
                    "bad_btmh",
                    {
                        "signing_key_id": "sk-badbtmh",
                        "org_namespace": "acme",
                        "public_key": pub_a,
                        "key_status": "verified",
                        "btmh": "not-a-hex-btmh",
                        "sshsig": sig_a,
                    },
                ),
                (
                    "bad_valid_from",
                    {
                        "signing_key_id": "sk-badts",
                        "org_namespace": "acme",
                        "public_key": pub_a,
                        "valid_from": "not-a-timestamp",
                        "key_status": "verified",
                        "btmh": BTMH_V11,
                        "sshsig": sig_a,
                    },
                ),
            ]:
                state["signatures"] = [row]
                res = self._pf("verify", REPO, "--rev", REV, "--json", api_url=srv.url)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertFalse(json.loads(res.stdout.decode("utf-8"))["verified"], label)

            # 6. Strict --offline refuses missing local inputs and makes zero HTTP calls.
            before = len(srv.requests)
            offline_missing = self._pf("verify", REPO, "--rev", REV, "--offline", api_url=srv.url)
            self.assertNotEqual(offline_missing.returncode, 0)
            self.assertEqual(len(srv.requests), before)


if __name__ == "__main__":
    unittest.main()
