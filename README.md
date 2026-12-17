# Pirate Face CLI

Downloads HF models over BitTorrent from [Pirate Face](https://pirateface.co) seeders.

## Install

```sh
uv tool install pirateface
```

For the Hugging Face hook (transformers, diffusers, `hf download` pulling from the swarm), install into the environment where you run those tools:

```sh
uv add pirateface        # or: uv pip install pirateface
```

Or without installing: `uv run -p 3.13 --with pirateface python your_script.py`. Needs Python 3.12 or 3.13. With `uvx`, pass `-p 3.13`.

Anything that downloads through HF (transformers, diffusers, `hf download`) now pulls from the swarm. Files are checked against Hugging Face's SHA-256 before they are trusted; offline, with the cached index, the same bytes are checked against the torrent's own piece hashes. If a model isn't on Pirate Face or a peer stalls, that file comes from Hugging Face as usual. Set `PF_HF_FIRST=1` to reverse the order: Hugging Face first, swarm only when it fails.

## Commands

```sh
pf download org/model      # download into the Hugging Face cache (--local-dir DIR for a folder)
                            # (--accept-terms TERMS_ID if the listing is terms-gated)
pf download magnet|infohash  # raw target: the magnet's own trackers and web seeds (bare infohash: DHT only)
pf download org/model --file config.json  # one file only, repeatable (--no-upload, --no-dht, --max-download-rate 20)
pf seed org/model [FOLDER] # seed a model, submitting it after seeding if Pirate Face doesn't list it
                            # (--accept-terms TERMS_ID if the listing is terms-gated)
pf seed magnet|infohash FOLDER # raw target: magnet trackers/web seeds / bare infohash DHT only; FOLDER required, no submit
pf seed --hf-cache          # every complete model in the Hugging Face cache, asking per model
pf seed --from-cache        # seed already-listed torrents from cached files (qBittorrent)
pf seed --comfyui DIR       # also hash ComfyUI weight files, matched by content hash (implies --from-cache)
pf seed --upgrade [repo]    # relist v1 torrents as hybrid v1+v2 (per-file swarms); or switch to replacements
pf seed --dual-seed [repo]  # hardlink and add the v1.1 twin alongside Packing 1.0 (--dry-run to preview)
pf seed --update-trackers   # add your seeding tracker to torrents already seeding
pf seed --per-file          # one swarm per shared file (1 MiB+), on by default (--no-per-file to turn off)
pf seed --budget 200G       # download and seed the most-needed model files, in a dedicated folder
                            # (pf smart-seed --budget 200G is the same command)
                            # (--client qbittorrent runs the torrents in qBittorrent, which keeps seeding after pf stops)
pf submit --repo org/model FOLDER  # package and submit a folder (--dry-run to preview; still writes the output folder)
pf work                    # build torrents for queued model requests, streamed from Hugging Face
pf work --hashing-threads 3  # stream and hash up to three files of the same model at once
pf restore PATH            # upload .torrent files to fix a listing whose magnet stalls (prompts first; -y skips the prompt)
pf index [--sync]          # the cached magnet index: what it holds, and mirror the newest build
pf find-model FILE         # which listed models hold this file (sha256)
pf keep publish|resolve    # a model's magnet on the DHT, found by its repo id
pf origin <path...>        # where local files came from (--index for a trust-index.jsonl.gz offline)
pf dedupe                  # duplicate Hugging Face cache blobs (--apply to hardlink, default dry run)
```

After the first successful `pf download` or magnet seed on a machine, one line asks for a star. Set `PF_NO_STAR_HINT=1` or `PF_QUIET=1` to suppress it.

`pf work` streams queued models from Hugging Face into memory and builds their torrents without saving model bytes to disk. By default it processes one file at a time, saving completed pieces and the unfinished file's SHA-256 state every few seconds. Without the native hasher it saves progress at file boundaries.

Use `pf work --hashing-threads N` (1–256, default 1) to download and hash up to N files of a model concurrently. All streams share one lease and one `--max-download-rate` budget. This helps with sharded models. A single large file still uses one stream. Parallel jobs checkpoint completed files in torrent order. After an interruption, files beyond that saved prefix are read again. If the checkpoint already contains a partial file, the worker finishes that job sequentially to preserve the saved pieces.

An interrupted run resumes its private checkpoint while the lease is active. A new lease for the same revision and files can reuse it. The worker discards an invalid checkpoint and rebuilds from scratch. `pf work --clear-progress` discards the saved hashes while keeping the lease. `--name` keeps concurrent workers' checkpoints apart.

Run `pf <command> --help` for every flag.

## When Pirate Face is down

The site's magnet index lists every model's magnet as a weekly torrent, mirrored into `$PF_CACHE/index/shards/`. When Pirate Face cannot be reached, a listed model in that copy still downloads: checked against the Hugging Face fingerprint first, and when Hugging Face cannot answer, against the torrent's own piece hashes via the infohash the shard commits to.

```sh
pf index          # the build this copy holds, how many models, whether the site has a newer one
pf index --sync   # mirror the build the site names, replacing copies the build has changed
pf index --add    # add every magnet in the index to qBittorrent, your seeding tracker on new ones
```

## Keeping a model findable

`pf keep` stores a pointer from a repo id to a torrent on the BitTorrent DHT (BEP 44), under a key anyone can derive from the id. When a model leaves Hugging Face and is no longer listed, whoever still holds a copy can publish its magnet, and anyone who knows the repo id can find it. The pointer itself is DHT-only; `resolve` also asks Pirate Face first for the witness record it holds for the id.

```sh
pf keep publish FILE.torrent --repo org/model   # add it to the pointer, refresh every 30 min until Ctrl-C
pf keep resolve org/model                       # the magnets the pointer holds
pf keep resolve org/model --files               # with each witnessed file's sha256
```

A pointer keeps up to 4 torrents, newest first; publishing keeps what others published. Anyone can write it, so it is a way to find a torrent, not proof of where it came from: your torrent client checks every piece against the infohash it names. Keep the files seeded (for example `pf seed <magnet> FOLDER`), or the pointer leads nowhere. `resolve` first prints the witness record Pirate Face holds for the id, if any (the revision, file count and size it saw on Hugging Face), then the pointer and the commands to download, seed and republish it.

## Settings

| Variable | |
|---|---|
| `PIRATEFACE_KEY` | Account key (otherwise asked once and saved) |
| `QBT_URL`, `QBT_USER`, `QBT_PASS` | qBittorrent Web UI (default `http://localhost:8080`) |
| `OLLAMA_MODELS` | Ollama model store root (default: the detected Ollama model directory) |
| `TR_HOST`, `TR_AUTH` | Transmission RPC (default `localhost:9091`), `user:pass` |
| `SPILL_SOCKET` | [spill](https://spill.rs) control socket (default: platform user socket; requires spill >= 0.8.4) |
| `HF_TOKEN` | Hugging Face access token for gated repos (read from the environment only). Every `pf work` stream uses it for requests to the configured Hub endpoint; this does not change Pirate Face lease limits. |
| `PF_DISABLE` | Set to `1` to turn the download hook off |
| `PF_HF_FIRST` | `1` = download from Hugging Face first, swarm only when it fails |
| `PF_NO_BLOCK_PROOFS` | `1` = `pf work`, `submit` and `seed` submit without block proofs (default: they prove random 16 KiB blocks against the torrent's v2 hashes) |
| `PF_LISTEN` | libtorrent listen interfaces (default `0.0.0.0:0,[::]:0`; `127.0.0.1:0,[::1]:0` when `PF_NO_INCOMING` is set). Always wins over `PF_NO_INCOMING` |
| `PF_NO_INCOMING` | `1` = bind localhost only (`127.0.0.1:0,[::1]:0`); explicit `PF_LISTEN` overrides it |
| `PF_CACHE` | cache directory (default `~/.cache/pirateface`); index shards live here |
| `PIRATEFACE_SEEDS` | folder for seeded models and links (default `~/pirateface-seeds`) |
| `PF_API` | site API base (default `https://pirateface.co`) |
| `PF_API_BASE` | trust lookup base for `pf origin` (falls back to `PF_API`) |
| `PF_NO_RESCUE` | `1` = don't send the rescue request for a missing model |
| `PF_DEBUG` | `1` = verbose libtorrent alerts and debug output |
| `PF_NO_UPLOAD` | `1` = share nothing while downloading (capped at 1 byte/s); overrides `PF_MAX_UPLOAD_RATE` |
| `PF_MAX_UPLOAD_RATE` | decimal MB/s cap on swarm uploads, e.g. `5` for 5 MB/s (same range and validation as `--max-upload-rate`; invalid values are rejected at startup) |
| `PF_NO_DHT` | `1` = no DHT: peers come from trackers and web seeds only. The DHT announces infohashes to the public distributed hash table; LSD is also disabled |
| `PF_HASHING_THREADS` | files hashed in parallel while building a torrent (1-256; `--hashing-threads` overrides) |
| `PF_METADATA_TIMEOUT` | seconds to wait for a torrent's file list (default 30) |
| `PF_STALL_TIMEOUT` | seconds of no progress before a download gives up (default 60) |
| `PF_ONLY_STALL_TIMEOUT` | the stall budget when the swarm is the only path (default 600) |

Downloads use libtorrent's defaults: listen on `0.0.0.0:0,[::]:0` (change via `PF_LISTEN`; bind loopback only via `PF_NO_INCOMING`), DHT peer discovery (LSD is disabled), and uncapped upload while downloading. UPnP port mapping is disabled, and no port is opened for a downloading client.

These settings also apply in Hugging Face hook mode, where no CLI flags are parsed: `PF_NO_UPLOAD`, `PF_MAX_UPLOAD_RATE` and `PF_NO_DHT` become the session's defaults, and explicit `pf download` flags still override them. In hook mode the fetched torrent stays open (and seeding) for the life of the Python process unless capped or disabled, so a long-running process such as a training run uploads at no limit unless you set one.

## Development

```sh
uv run --group dev ruff check
```

## Contributing

- One change per PR, small enough to read in one sitting.
- Please don't add tests for now. We're still settling how we test, so check your change by hand and say how in the PR.
- `uv run --group dev ruff check` and `ruff format --check` should pass with nothing new.
- When you replace code, delete the old code. No disabled flags or leftover branches.
- Fix problems where they start rather than adding special cases around them.
- If Pirate Face can't be reached, say so and carry on. Never crash, and never write outside the model folder.
- Add your Pirate Face username to the PR so we can credit you.

## Community Contributors

<p align="center">
  <a href="https://github.com/ZeroPointSynergy"><img src="https://github.com/ZeroPointSynergy.png" width="48" height="48" alt="ZeroPointSynergy"></a>
  <a href="https://github.com/dmitryrn"><img src="https://github.com/dmitryrn.png" width="48" height="48" alt="dmitryrn"></a>
  <a href="https://github.com/AndriiZvorygin"><img src="https://github.com/AndriiZvorygin.png" width="48" height="48" alt="AndriiZvorygin"></a>
  <a href="https://github.com/chloecaffeinexo"><img src="https://github.com/chloecaffeinexo.png" width="48" height="48" alt="chloecaffeinexo"></a>
</p>
