<p align="center">
  <img src="assets/s3mirror-readme-hero.svg" width="960" alt="s3mirror - no vendor lock-in, copy what changed. Buckets and objects between S3-compatible endpoints, one config, clear logs.">
</p>

<p align="center">
  <a href="https://github.com/netspeedy/s3mirror/actions/workflows/lint.yml"><img src="https://img.shields.io/github/actions/workflow/status/netspeedy/s3mirror/lint.yml?branch=main&style=flat-square&label=lint" alt="Lint"></a>
  <a href="https://github.com/netspeedy/s3mirror/actions/workflows/container-image.yml"><img src="https://img.shields.io/github/actions/workflow/status/netspeedy/s3mirror/container-image.yml?style=flat-square&label=container" alt="Container"></a>
  <a href="https://github.com/netspeedy/s3mirror/releases"><img src="https://img.shields.io/github/v/release/netspeedy/s3mirror?sort=semver&style=flat-square" alt="Release"></a>
  <a href="https://github.com/netspeedy/homebrew-tap"><img src="https://img.shields.io/badge/Homebrew-tap-FBB040?style=flat-square&logo=homebrew&logoColor=black" alt="Homebrew tap"></a>
  <a href="https://github.com/netspeedy/s3mirror/pkgs/container/s3mirror"><img src="https://img.shields.io/badge/GHCR-published-2088FF?style=flat-square&logo=github" alt="GHCR"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2EA043?style=flat-square" alt="License"></a>
</p>

---

s3mirror copies buckets and objects from one S3-compatible endpoint to another:
AWS S3, MinIO, Ceph, Wasabi, Backblaze B2 or anything else that speaks the S3 API.
It finds every source bucket, creates any that are missing at the destination, and
copies objects that are new or whose size has changed. It can also remove objects
that exist only at the destination, so the destination ends up a true mirror.

It's one Python script with one config file, built on `boto3` so what it does is
easy to read and audit. It started as an alternative to vendor-specific mirror
tooling. Its logs work for a person at a terminal and for cron, systemd timers or
CI, and the exit code tells a scheduler whether the run went cleanly.

**Quick links:** [Install](#install) · [Try it](#try-it) · [Docs](https://netspeedy.github.io/s3mirror/) · [Deletion](https://netspeedy.github.io/s3mirror/how-it-works/deletion/) · [Config keys](https://netspeedy.github.io/s3mirror/reference/configuration/) · [CLI reference](https://netspeedy.github.io/s3mirror/reference/cli/) · [Releases](https://github.com/netspeedy/s3mirror/releases)

## Install

On macOS or Linux, Homebrew is the easiest route:

```bash
brew install netspeedy/tap/s3mirror
```

> Recent Homebrew won't install from a third-party tap until you trust it. If it refuses, run `brew trust netspeedy/tap` once and install again.

The container image is published to GHCR for `linux/amd64` and `linux/arm64`:

```bash
docker pull ghcr.io/netspeedy/s3mirror:latest
```

Or run it from a checkout. It needs Python 3.11 or newer, and its only
dependencies are `boto3`, `urllib3` and `PyYAML`:

```bash
git clone https://github.com/netspeedy/s3mirror.git
cd s3mirror
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

From a checkout the command is `python3 s3mirror.py` rather than `s3mirror`.

## Try it

Put both endpoints in a config file. Anything you leave out takes its default, so
this is enough to start:

```yaml
source:
  endpoint_url: "https://s3.source.example.com"
  aws_access_key_id: "SOURCE_ACCESS_KEY"
  aws_secret_access_key: "SOURCE_SECRET_KEY"

destination:
  endpoint_url: "https://s3.destination.example.com"
  aws_access_key_id: "DEST_ACCESS_KEY"
  aws_secret_access_key: "DEST_SECRET_KEY"
```

Make the first run copy-only, so nothing at the destination is deleted:

```bash
s3mirror --config config.yaml --no-delete
```

This run was against two local test endpoints. The destination already had
`app-data` with one matching object, one older copy of `config/settings.json` and a
stray `exports/old-report.csv`:

```text
======================================================================
S3 BUCKET MIRROR
Session started: 2026-11-04 02:39:49
======================================================================
✓ Source connected successfully (2 buckets)
✓ Destination connected successfully (1 buckets)

Starting synchronization of 2 bucket(s)
Performance: 20 workers, 8.0MB multipart threshold

======================================================================
[1/2]: app-data
======================================================================
  Source: 4 objects
  Destination: 3 objects
  Actions: 3 to copy (100.8KB), 0 to delete
  ✓ Copied 3 objects in 0.0s (9.9MB/s)
  ✓ Bucket completed in 0.0s

======================================================================
[2/2]: media-assets
======================================================================
  ✓ Created bucket: media-assets
  Source: 2 objects
  Destination: 0 objects
  Actions: 2 to copy (742.2KB), 0 to delete
  ✓ Copied 2 objects in 0.0s (112.1MB/s)
  ✓ Bucket completed in 0.0s

======================================================================
FINAL SUMMARY
======================================================================
Started:  2026-11-04 02:39:49
Finished: 2026-11-04 02:39:49
Duration: 0.1s (0s)

Buckets:
  - Processed: 2
  - Created:   1

Objects:
  - Copied:    5
  - Deleted:   0

Data transferred: 843.0KB
Average throughput: 14.7MB/s

✓ Status: COMPLETED SUCCESSFULLY
======================================================================
```

The two new exports and the changed `settings.json` were copied, the matching
export was skipped, and `media-assets` was created and filled. Run it again
without `--no-delete` and the stray `old-report.csv` is removed as well, because
deleting destination-only objects is on by default. Add `--debug` to see every
decision. `--show-config` prints the configuration s3mirror will actually use,
with the secret keys redacted and the access key IDs shortened to their first and
last four characters.

Before a real first run:

1. Give s3mirror its own source credential, with read access to the buckets you want mirrored.
2. Give it its own destination credential that can list, create buckets and upload, plus delete if you'll allow deletion.
3. Run with `--no-delete` and `--debug` once, and check the bucket list, object counts and actions.
4. Only then let it delete, and for scheduled runs use `--log-file` and alert on a non-zero exit code.

## How it decides

For each source bucket it lists the objects on both sides with `list_objects_v2`
and compares them by key and size:

```mermaid
flowchart TD
    A[Source object] --> B{Same key exists on destination?}
    B -- No --> C[Copy object]
    B -- Yes --> D{Same byte size?}
    D -- No --> C
    D -- Yes --> E[Skip object]
    F[Destination-only object] --> G{delete_extraneous enabled?}
    G -- Yes --> H[Delete from destination]
    G -- No --> I[Keep on destination]
```

If either listing fails, on its first page or partway through, the bucket is
skipped with nothing copied or deleted and counted as an error, so a partial
listing never makes objects look extraneous.

It doesn't compare checksums, ETags, metadata, tags, storage class, ACLs,
retention settings or version history. That keeps it fast, but two objects with the
same key and size count as in sync even if their contents differ, metadata-only
changes aren't mirrored, and versioned history isn't replayed. Bucket policies and
lifecycle rules at the destination are left alone.

Copies stream from `get_object` into `upload_fileobj`, which switches to multipart
uploads above the configured threshold. Requests use path-style addressing and
botocore's adaptive retries: up to three retries, so four attempts in all.

## Configuration

The config file is YAML or JSON with four sections: `source`, `destination`,
`performance` and `sync`. This one sets every key:

```yaml
source:
  endpoint_url: "https://s3.source.example.com"
  aws_access_key_id: "SOURCE_ACCESS_KEY"
  aws_secret_access_key: "SOURCE_SECRET_KEY"
  region_name: "us-east-1"
  verify_ssl: true

destination:
  endpoint_url: "https://s3.destination.example.com"
  aws_access_key_id: "DEST_ACCESS_KEY"
  aws_secret_access_key: "DEST_SECRET_KEY"
  region_name: "us-east-1"
  verify_ssl: true

performance:
  max_workers: 20
  multipart_threshold: 8388608
  multipart_chunksize: 8388608
  max_concurrency: 10
  max_pool_connections: 50

sync:
  delete_extraneous: false
  exclude_buckets:
    - scratch-bucket
    - temporary-exports
```

`source` and `destination` take the same keys:

| Key | Default | Description |
|-----|---------|-------------|
| `endpoint_url` | placeholder | S3-compatible API endpoint URL. |
| `aws_access_key_id` | placeholder | Access key for the endpoint. |
| `aws_secret_access_key` | placeholder | Secret key for the endpoint. |
| `region_name` | `us-east-1` | Region passed to `boto3`, and on the destination, the region missing buckets are created in. Many non-AWS services still expect one. |
| `verify_ssl` | `true` | TLS certificate verification: `true`, `false`, or the path to a CA bundle for a private CA or a self-signed certificate. |

The endpoint and key defaults are the placeholders from the example above, such as
`https://s3.source.example.com` and `SOURCE_ACCESS_KEY`. They fail the connection
check, so set all three on both sides.

`verify_ssl` defaulted to `false` up to and including 1.0.4. A config that leaves it
out and points at an endpoint with a self-signed or private-CA certificate now fails
the connection check with `CERTIFICATE_VERIFY_FAILED`, so set it to the CA bundle's
path for that endpoint, or to `false` if you really can't verify it.

`performance` tunes transfers:

| Key | Default | Description |
|-----|---------|-------------|
| `max_workers` | `20` | Worker threads for copies and deletes. |
| `multipart_threshold` | `8388608` | Object size in bytes at which uploads become multipart. |
| `multipart_chunksize` | `8388608` | Multipart chunk size in bytes. Raised for an object that would need more than S3's 10,000 parts. |
| `max_concurrency` | `10` | Per-transfer concurrency in the `boto3` transfer config. |
| `max_pool_connections` | `50` | HTTP connection pool size for each S3 client. |

`sync` controls what gets mirrored:

| Key | Default | Description |
|-----|---------|-------------|
| `delete_extraneous` | `true` | Delete destination objects that don't exist in the source. |
| `exclude_buckets` | `[]` | Source bucket names to skip entirely. |

s3mirror checks the file when it loads it. An unknown section or key, such as a
misspelt `delete_extranous`, or a value of the wrong type, such as `max_workers:
"20"` or a plain string for `exclude_buckets`, stops it with exit code 1 and a list
of every problem, before it connects to anything.

## Command-line flags

Flags override the config for a single run.

| Flag | Description |
|------|-------------|
| `-c`, `--config FILE` | Config file, `.yaml`, `.yml` or `.json`. Every real run needs one. |
| `-w`, `--workers N` | Override `max_workers`. |
| `--no-delete` | Don't delete destination-only objects, whatever `delete_extraneous` says. |
| `-q`, `--quiet` | Errors only on the console. |
| `-d`, `--debug` | Verbose output, including every transfer decision. |
| `-l`, `--log-file FILE` | Write a full debug log to a file. The console shows only errors unless `--debug` is also set. |
| `--show-config` | Print the effective configuration with the keys redacted, then exit. |
| `--version` | Print the version and exit. |

## Running it on a schedule

For cron or a systemd timer, log to a file and keep the console quiet:

```bash
s3mirror --config /etc/s3mirror.yaml --log-file /var/log/s3mirror.log --quiet
```

s3mirror appends to the log file and starts each run with a session header, so you
can tail it or rotate it with the usual tools. It exits `0` when the run finishes
without errors and `1` when anything went wrong, including a bad config or an
endpoint it can't reach. A bad flag or flag value exits `2` before anything runs.
Ctrl+C exits `130`, and `SIGTERM` (from `kill`, `systemctl stop` or `docker stop`)
exits `143`. Either way, transfers already running finish and the rest are dropped.
Alert on any non-zero exit code. The final summary reports buckets processed and
created, objects copied and deleted, data transferred, average throughput and the
error count.

| Mode | Console | Log file | Typical use |
|------|---------|----------|-------------|
| Normal | Progress and summary | None | Interactive runs |
| `--debug` | Every decision, with levels | None | Troubleshooting |
| `--quiet` | Errors only | None | Minimal cron output |
| `--log-file` | Errors only, unless `--debug` is set | Full debug log with timestamps | Production automation |

## Container image

Stable releases are published to
[`ghcr.io/netspeedy/s3mirror`](https://github.com/netspeedy/s3mirror/pkgs/container/s3mirror)
with the tags `latest`, the version (`X.Y.Z`), the minor version (`X.Y`) and the Git
tag (`vX.Y.Z`). Mount the config and pass the same flags:

```bash
docker run --rm \
  -v "$PWD/config.yaml:/config/config.yaml:ro" \
  ghcr.io/netspeedy/s3mirror:latest \
  --config /config/config.yaml --no-delete --debug
```

For scheduled jobs, pin the version you've tested, from
[Releases](https://github.com/netspeedy/s3mirror/releases), in place of `X.Y.Z`, and
mount somewhere for the log:

```bash
docker run --rm \
  -v /etc/s3mirror.yaml:/config/config.yaml:ro \
  -v /var/log/s3mirror:/logs \
  ghcr.io/netspeedy/s3mirror:X.Y.Z \
  --config /config/config.yaml --log-file /logs/s3mirror.log --quiet
```

## Safety

s3mirror can delete data from the destination, and with the default config it
will. With `delete_extraneous: true`, anything at the destination that isn't in the
source is removed, including objects someone wrote straight to the destination on
purpose. Use `--no-delete` for a single run, or set `delete_extraneous: false` to
turn it off for good.

Give it credentials that can only do what the mirror needs, and exclude buckets
that are temporary or test-only, or whose destination copy holds objects the
source doesn't, since deletion would remove them. Before you turn deletion on,
make sure anything critical is backed up somewhere else. Try new
endpoints and credential changes against a non-production bucket first.

## Troubleshooting

If connecting fails, run with `--debug` and check the endpoint URL and scheme, the
keys, the region the provider expects, `verify_ssl`, and whether firewalls, DNS or
proxies let the machine reach both endpoints. If destination buckets aren't
created, the destination credential probably can't create buckets, or the provider
wants them created in a particular region or ahead of time.

If an object you expected to be copied wasn't, its key and size already match, so
s3mirror treats it as in sync. Delete or rename the destination copy to force a
copy. If cron output is too noisy, use `--quiet` with `--log-file`. With
`verify_ssl: false`, s3mirror logs one `⚠ TLS certificate verification is off`
line for that endpoint in place of `urllib3`'s per-request warnings, but the TLS
risk is still there.

## Development

Install the runtime and development dependencies, then run the same checks the
Lint workflow runs on every pull request:

```bash
python3 -m pip install -r requirements.txt
python3 -m pip install black isort pylint pytest "moto[s3,server]"
black --check s3mirror.py tests
isort --check-only s3mirror.py tests
pylint s3mirror.py tests
make test
make container-smoke
```

The tests in `tests/test_mirror.py` run s3mirror against two moto S3 servers on
localhost, one for each side, so you don't need network access or credentials to
run them.

The Lint workflow runs the Python checks on 3.11 to 3.14, smoke-tests the
container, and builds and checks the website too. Pushes to `main` get black and
isort applied automatically. Dependabot looks at the Python packages, the Docker
base image, the Actions and the website every week, and its pull requests merge
themselves once they're green.

Releases follow `__version__` in `s3mirror.py`. To release a change of your own,
bump it in the pull request. Once that's on `main`, Automated Release tags
`v<__version__>`, and the tag publishes the container image, the formula in
[netspeedy/homebrew-tap](https://github.com/netspeedy/homebrew-tap) and the GitHub
release, with notes from the pull requests since the last one.

Updates from Dependabot, Renovate and this repository's own workflows release
themselves. When every release-bearing commit since the last tag (`feat:`, `fix:`,
`deps:`, `build:` and the like) came from one of them, Automated Release bumps
`__version__` itself and then tags the new version. Dependabot titles Python and
base-image updates `deps:`, so those ship on their own, while Actions updates are
`ci:` and website updates `chore:`, which don't release.

The [docs site](https://netspeedy.github.io/s3mirror/) is built with Astro and
Starlight from `website/`, and its [README](website/README.md) covers the `make
website-*` targets and how the site is published. The docs are versioned by release
line: when a new minor or major ships, GitHub Release archives the outgoing line's
docs, and the site serves them under `/s3mirror/vX.Y/`. If you change a flag, a config
key, a log line or what gets deleted, update the matching pages in the same change.
`tests/test_docs.py` fails until the CLI reference page lists exactly the flags the
parser accepts. [AGENTS.md](AGENTS.md) has the repository's conventions in full.

Contributions are welcome. Checksum-aware change detection, mirroring metadata,
tags or storage class, and notes on particular providers would all be useful. Keep
pull requests focused, run the checks above, and say plainly if a change affects
deletion, safety or compatibility.

The banner, the social card, and the website's share card, mark and icons all come
from `scripts/readme/build_readme_hero.py`. Change them there and run `make
readme-hero` to rebuild the lot; you'll need `uv` and Chrome or Chromium. GitHub
has no API for social previews, so the social card is uploaded by hand in the
repository settings.

## License

Copyright © 2026 [Simon Oakes](https://github.com/soakes). Released under the
[MIT License](LICENSE).

`s3mirror` is an independent community tool and is not affiliated with, endorsed
by, or sponsored by AWS or any of the storage providers it works with.
