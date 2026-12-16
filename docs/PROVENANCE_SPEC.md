# Labs Provenance Standard v1

Cryptographic release provenance for open-weight model torrents using stock OpenSSH `SSHSIG` Ed25519 signatures.

## Overview

A BitTorrent infohash proves that downloaded bytes match a torrent's `info` dictionary, but by itself it does not prove which lab authored the release. Labs Provenance v1 lets a model publisher sign a deterministic release statement over a torrent's Packing Standard v1.1 `btmh` (BEP 52 SHA-256 infohash) with a standard OpenSSH Ed25519 key.

Anyone can verify a signature offline using stock `ssh-keygen` and an `allowed_signers` file, with zero dependency on Pirate Face servers or custom cryptographic libraries. Online verification additionally checks external key anchors and revocation state.

Design choices fixed by this specification:

- **Signature primitive:** OpenSSH `SSHSIG` (version 1) detached signatures.
- **Key algorithm:** Ed25519 (`ssh-ed25519`) only.
- **Namespace:** `pirateface-v1` (`-n pirateface-v1`).
- **Signed digest:** always the Packing Standard v1.1 `btmh` (64 lowercase hex SHA-256 of `bencode(info)`).
- **Key identity:** 1-to-many revocable org signing keys bound to an org namespace and domain via at least one neutral external anchor (`x`, `web`, or `dns_txt`).

## 1. Canonical Signed Payload

The signed message MUST be UTF-8 encoded, use LF (`0x0A`) line endings, have no trailing spaces on any line, and end with a single trailing LF:

```text
pirateface-provenance-v1
repo=<org>/<repo>
rev=<revision>
btmh=<v1.1_btmh>
```

Byte-for-byte grammar:

```text
"pirateface-provenance-v1\n"
"repo=" <org> "/" <repo> "\n"
"rev=" <revision> "\n"
"btmh=" <v1.1_btmh> "\n"
```

### Field rules

| Field | Format | Rules |
| --- | --- | --- |
| Header | `pirateface-provenance-v1` | Exact literal first line. |
| `repo` | `<org>/<repo>` | Canonical repository identifier preserving exact case (e.g. `unsloth/Qwen4-35B-A3B-GGUF`). No leading/trailing slashes or whitespace. |
| `rev` | `<revision>` | Immutable 40-character lowercase hex Git commit SHA (e.g. `3ef64303abd0e81681d257437fc35d1ab0d49519`). Mutable branch refs such as `main` MUST NOT be signed. |
| `btmh` | `<v1.1_btmh>` | 64-character lowercase hex SHA-256 of `bencode(info)` for the Packing Standard v1.1 torrent (raw hex without `urn:btmh:1220` prefix). |

### Why v1.1 `btmh` is mandatory

Under [Packing Standard v1.1](PACKING_SPEC.md), `info.name` for a `repo@revision` pack is `<org>--<repo>@<commit_12>`, whereas legacy v1.0 torrents used the bare `<repo>` name. Changing `info.name` changes both `btih` and `btmh`.

Active swarms may temporarily serve a v1.0 torrent while migrating to v1.1. Signing the v1.1 `btmh` exclusively guarantees that:

1. Flipping a live listing from v1.0 to v1.1 never invalidates previously issued lab signatures.
2. Every signature commits via SHA-256 to the BEP 52 Merkle roots of all files in the release, rather than SHA-1 (`btih`).

Signing tools MUST resolve or verify the v1.1 `btmh` and MUST refuse to silently sign a v1.0 `btmh`.

## 2. Signature Format (`SSHSIG`)

Signatures follow OpenSSH's `PROTOCOL.sshsig` detached signature format:

- **Format version:** `1` (magic preamble `SSHSIG`).
- **Key type:** `ssh-ed25519` only. Verifiers MUST reject signatures created with other key types (such as RSA or ECDSA).
- **Namespace:** `pirateface-v1`. Verifiers MUST require `-n pirateface-v1` so signatures from git commits, SSH logins, or other applications cannot be replayed as model provenance.
- **Hash algorithm:** `sha512` (OpenSSH default) or `sha256`.
- **Encoding:** standard ASCII-armored PEM block delimited by `-----BEGIN SSH SIGNATURE-----` and `-----END SSH SIGNATURE-----` using LF line endings.

## 3. Key Identity, Lifecycle, and Anchors

An organization can hold multiple revocable signing keys over time (for key rotation, separate release pipelines, or hardware isolation). Keys are modeled 1-to-many per organization namespace rather than 1:1 per user account.

### Key record fields

| Field | Type | Meaning |
| --- | --- | --- |
| `signing_key_id` / `key_id` | string | Key identifier / fingerprint (`SHA256:...` of the public key wire blob). |
| `org_namespace` | string | Organization namespace claimed by the key (e.g. `acme`). |
| `domain` | string (optional) | Organization domain used for web or DNS TXT anchoring (e.g. `acme.ai`). |
| `public_key` (`pubkey` on POST) | string | OpenSSH Ed25519 public key (`ssh-ed25519 <base64>`). |
| `valid_from` | ISO-8601 UTC | Timestamp from which the key is valid. |
| `revoked_at` | ISO-8601 UTC or null | Timestamp when the key was revoked, or `null` if active. |
| `key_status` | enum | One of `verified`, `unanchored`, or `revoked`. |
| `anchor_type` / `anchor_proof` | string or null | External anchor kind (`x`, `web`, or `dns_txt`) and proof URL/domain/value (or structured `anchor` object on POST). |

### Lifecycle and trust semantics

1. **Staged (`unanchored`):** Submitting a signature for a new key via `POST /api/signatures` (or staging via `pf keygen`) records the key with `status='unanchored'`. Because anyone can register an unanchored key for any organization name, `allowed_signers` output and `/api/torrents` include only `verified` keys, and verifiers MUST flag `unanchored` keys explicitly as unanchored/unverified and MUST NEVER report them as anchored or verified organization identity.
2. **Anchored (`verified`):** A key moves to `status='verified'` once bound by at least one neutral external anchor. Anchors MUST NOT require mentioning Pirate Face or using any Pirate Face-specific label or subdomain prefix; proof binds the organization's X account or domain directly to the raw Ed25519 public key (`ssh-ed25519 <base64>`) or its OpenSSH `SHA256:<fingerprint>`:
   - **X post (`x`):** A public post from the organization's official X account containing the raw Ed25519 public key (`ssh-ed25519 <base64>`) or its `SHA256:<fingerprint>`.
   - **Web page (`web`):** Any HTTPS page on the organization's own domain (for example a docs or security page, or `/.well-known/...`) scanned for the raw Ed25519 public key or its `SHA256:<fingerprint>`.
   - **DNS TXT record (`dns_txt`):** A neutral DNS TXT record on the organization's own domain (apex or chosen host; no platform-specific subdomain prefix or Pirate Face branding required) containing the raw Ed25519 public key or its `SHA256:<fingerprint>`.
3. **Revoked (`revoked`):** When `revoked_at` is set, the key is revoked (`key_status='revoked'`). Online verifiers MUST reject signatures made by revoked keys and display the revocation timestamp.

### HTTP API contract

#### Signature submission (`POST /api/signatures`)

```json
{
  "repo": "<org>/<repo>",
  "rev": "<revision>",
  "btmh": "<64-hex-v1.1-btmh>",
  "sshsig": "-----BEGIN SSH SIGNATURE-----\n...\n-----END SSH SIGNATURE-----\n",
  "pubkey": "ssh-ed25519 <base64>",
  "org_namespace": "<org>",
  "domain": "<optional domain>",
  "anchor": {
    "type": "web",
    "url": "https://<domain>/.well-known/signing-keys.txt"
  }
}
```

- `pubkey` fingerprint is `SHA256:...` of the decoded OpenSSH public key blob.
- `domain` and `anchor` are optional. `anchor.type` accepts `"x"`, `"web"`, or `"dns_txt"` (`"dns"` accepted as an alias for `"dns_txt"`), with optional `"url"`, `"domain"`, and `"value"` fields as applicable.
- New keys stage with `status='unanchored'`.

#### Read and verification endpoints

- **`GET /api/signatures?btmh=<64-hex>`** or **`GET /api/signatures?repo=<org>/<repo>&rev=<rev>`**: returns all matching signatures with full `sshsig`, `public_key`, `signing_key_id`, `fingerprint`, `org_namespace`, `key_status` (`verified` | `unanchored` | `revoked`), `revoked_at`, `anchor_type`, and `anchor_proof` (so `pf verify` performs full local cryptographic verification and distinguishes revoked and unanchored keys from missing signatures), plus `allowed_signers` lines for `verified` keys only (`-I <org_namespace> -n pirateface-v1`).
- **`GET /api/torrents`**: exposes server-verified (`status='verified'`) signature summaries (`signingKeyId`, `orgNamespace`, `domain`, `fingerprint`, `anchorType`, `anchorProof`, `btmh`, `signedAt`) alongside torrent metadata. Because these summary rows omit `sshsig` and `public_key`, a client MUST NOT report them as cryptographically verified.

### Online verification rules

When verifying online, a verifier MUST check all of the following before reporting a release as verified:

1. The SSHSIG parses cleanly as `ssh-ed25519` in namespace `pirateface-v1`.
2. The public key and fingerprint embedded in the SSHSIG match the non-empty `public_key` (and `fingerprint`, when present) returned by the API; verifiers MUST NOT fall back to verifying against a self-embedded key alone.
3. `ssh-keygen -Y verify` succeeds over the exact canonical payload bytes for `<org>/<repo>`, `<revision>`, and `<v1.1_btmh>` with an empty SSHSIG `reserved` field.
4. Both `org_namespace` and `btmh` are present and match `<org>` (case-insensitive) and `<v1.1_btmh>` respectively.
5. `revoked_at` is null (not revoked) and `valid_from` (if present) is a valid ISO-8601 timestamp not in the future.
6. `key_status` is `verified` (anchored). If the signature is cryptographically valid but `key_status` is `unanchored`, the verifier MUST flag it explicitly as unanchored/unverified and MUST NOT report it as anchored.

## 4. Offline Verification with Stock OpenSSH

Offline verification requires only stock OpenSSH (`ssh-keygen` >= 8.2) and an `allowed_signers` file containing the trusted lab's public key.

### `allowed_signers` format

Each line binds an `<org_namespace>` principal (or a key-scoped `<key_id>`) to the `pirateface-v1` namespace and an Ed25519 public key:

```text
<org_namespace> namespaces="pirateface-v1" ssh-ed25519 <base64-key-blob>
```

Example (matches lines returned by `GET /api/signatures` and `pf keygen --org <org>`):

```text
acme namespaces="pirateface-v1" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI...
```

### Signing with stock `ssh-keygen`

Write the canonical payload (LF endings, single trailing newline) to `payload.txt`:

```sh
printf 'pirateface-provenance-v1\nrepo=%s\nrev=%s\nbtmh=%s\n' \
  'unsloth/Qwen4-35B-A3B-GGUF' \
  '3ef64303abd0e81681d257437fc35d1ab0d49519' \
  'd0ec013e7d72f63c5e181f81e1d0defffdb2a0343fb1d72621c678af412d0815' \
  > payload.txt

ssh-keygen -Y sign -f path/to/id_ed25519 -n pirateface-v1 < payload.txt > model.sig
```

### Verifying with stock `ssh-keygen`

```sh
ssh-keygen -Y verify \
  -f allowed_signers \
  -I acme \
  -n pirateface-v1 \
  -s model.sig < payload.txt
```

On success, OpenSSH exits `0` and prints:

```text
Good "pirateface-v1" signature for acme with ED25519 key SHA256:...
```

To discover which principal in `allowed_signers` matches a signature before verifying:

```sh
ssh-keygen -Y find-principals -f allowed_signers -s model.sig
```

## 5. CLI Usage

`pirateface` provides three commands built directly on stock OpenSSH `SSHSIG`:

```sh
# 1. Generate a local Ed25519 signing keypair and stage it as unanchored
pf keygen --org acme

# 2. Sign a release (resolves v1.1 btmh from --btmh, --torrent, or the API)
pf sign acme/MyModel --rev 3ef64303abd0e81681d257437fc35d1ab0d49519 \
  --btmh d0ec013e7d72f63c5e181f81e1d0defffdb2a0343fb1d72621c678af412d0815 \
  --out model.sig

# 3. Verify offline with an allowed_signers file or public key
pf verify acme/MyModel --rev 3ef64303abd0e81681d257437fc35d1ab0d49519 \
  --btmh d0ec013e7d72f63c5e181f81e1d0defffdb2a0343fb1d72621c678af412d0815 \
  --signature model.sig --allowed-signers allowed_signers --offline

# 4. Verify online (fetches signatures + anchor/revocation state from the API)
pf verify acme/MyModel --rev 3ef64303abd0e81681d257437fc35d1ab0d49519
```

## 6. Out of Scope for Phase 1 (Phase 2)

The following items are intentionally deferred to Phase 2 and are not required by Phase 1 clients:

- **Weekly `provenance-index` torrent dataset:** A weekly Pirate Face root-signed snapshot of anchored org keys, revocations, and release signatures distributed over BitTorrent for fully offline anchored verification when the API is unreachable.
- **Web UI presentation:** Signed-by badges, proof popovers, and org key management pages on the web frontend.
