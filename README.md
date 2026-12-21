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
It finds every source bucket, or the ones you name, creates any that are missing at
the destination, and copies objects that are new or changed, keeping their metadata
and ETags and checking every copy against the source. It can also remove objects
that exist only at the destination, so the destination ends up a true mirror, and
`--verify` checks that it is without writing anything.

It's one Python script with one config file, built on `boto3` so what it does is
easy to read and audit. It started as an alternative to vendor-specific mirror
tooling. Its logs work for a person at a terminal and for cron, systemd timers or
CI, and the exit code tells a scheduler whether the run went cleanly.

**Quick links:** [Install](#install) · [Try it](#try-it) · [Docs](https://netspeedy.github.io/s3mirror/) · [Deletion](https://netspeedy.github.io/s3mirror/how-it-works/deletion/) · [Verification](https://netspeedy.github.io/s3mirror/how-it-works/verification/) · [Config keys](https://netspeedy.github.io/s3mirror/reference/configuration/) · [CLI reference](https://netspeedy.github.io/s3mirror/reference/cli/) · [Releases](https://github.com/netspeedy/s3mirror/releases)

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
2026-12-21T20:06:55Z INFO  sync       s3mirror 1.4.0 mirror started
2026-12-21T20:06:55Z INFO  sync         Build:        1.4.0
2026-12-21T20:06:55Z INFO  sync         Source:       http://127.0.0.1:9000
2026-12-21T20:06:55Z INFO  sync         Destination:  http://127.0.0.1:9001
2026-12-21T20:06:55Z INFO  sync         Buckets:      all on the source
2026-12-21T20:06:55Z INFO  sync         Workers:      20
2026-12-21T20:06:55Z INFO  sync         Delete limit: deletes off
2026-12-21T20:06:55Z INFO  sync         Compare:      etag
2026-12-21T20:06:55Z INFO  sync         Verify:       checksums
2026-12-21T20:06:55Z INFO  sync       Source connected | buckets=2
2026-12-21T20:06:55Z INFO  sync       Destination connected | buckets=1
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=success bucket=app-data objects=4 copied=3 deleted=0 size=100.8KiB duration=0s
2026-12-21T20:06:55Z INFO  bucket     Bucket created | bucket=media-assets region=us-east-1
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=success bucket=media-assets objects=2 copied=2 deleted=0 size=742.4KiB duration=0s
2026-12-21T20:06:55Z INFO  sync       Run finished | result=success buckets=2 failed=0 copied=5 deleted=0 size=843.2KiB duration=0s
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
5. After a run that matters, run `--verify` and check it finishes with `result=success`.

## How it decides

For each source bucket it lists the objects on both sides with `list_objects_v2`
and compares them by key, size and ETag:

```mermaid
flowchart TD
    A[Source object] --> B{Same key exists on destination?}
    B -- No --> C[Copy object]
    B -- Yes --> D{Same byte size?}
    D -- No --> C
    D -- Yes --> J{Same ETag?}
    J -- No --> C
    J -- Yes --> E[Skip object]
    F[Destination-only object] --> G{delete_extraneous enabled?}
    G -- Yes --> H[Delete from destination]
    G -- No --> I[Keep on destination]
```

If either listing fails, on its first page or partway through, the bucket is
skipped with nothing copied or deleted and counted as an error, so a partial
listing never makes objects look extraneous.

Comparing ETags works because each copy keeps the source's ETag. A plain object
goes across in one streamed PUT with the source's MD5 as its `Content-MD5`, so the
destination refuses anything but the source's bytes. A multipart object is streamed
in the same number of parts of the same size, each checked against the ETag the
destination gives it, so the copy's ETag can be checked against the source's. Copies carry Content-Type,
Content-Encoding, Content-Disposition, Content-Language, Cache-Control, Expires,
the website redirect and user metadata. An object whose part size s3mirror can't
work out is still copied, but named in a warning as not verified, and copied again
on later runs. For a store whose ETags aren't MD5s, such as AWS with SSE-KMS, set
`verify_checksums: false` and `compare: size`.

It doesn't compare metadata, tags, storage class, ACLs, retention settings or
version history, so a change to an object's metadata alone isn't mirrored, though
`--verify-metadata` reports it. Tags, storage class, ACLs and retention aren't
copied, and versioned history isn't replayed. Bucket policies and lifecycle rules
at the destination are left alone.

Requests use path-style addressing and botocore's adaptive retries: up to three
retries, so four attempts in all. A part that still fails is read from the source
and sent again, and a copy that still fails is started again from the source, each
up to three attempts.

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
  include_buckets: []
  exclude_buckets:
    - scratch-bucket
    - temporary-exports
  compare: etag
  verify_checksums: true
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
check, so set all three on both sides, in the file or in the environment:
`S3MIRROR_SOURCE_ENDPOINT_URL`, `S3MIRROR_SOURCE_ACCESS_KEY_ID`,
`S3MIRROR_SOURCE_SECRET_ACCESS_KEY` and the same three with `DESTINATION` win over
the file, so the keys can come from a secret store or a Kubernetes Secret and never
be written to disk.

`verify_ssl` defaulted to `false` up to and including 1.0.4. A config that leaves it
out and points at an endpoint with a self-signed or private-CA certificate now fails
the connection check with `CERTIFICATE_VERIFY_FAILED`, so set it to the CA bundle's
path for that endpoint, or to `false` if you really can't verify it.

`performance` tunes transfers:

| Key | Default | Description |
|-----|---------|-------------|
| `max_workers` | `20` | Worker threads for copies, deletes and checks. |
| `multipart_threshold` | `8388608` | With `verify_checksums: false`, object size in bytes at which uploads become multipart. |
| `multipart_chunksize` | `8388608` | Part size in bytes where s3mirror chooses it, rather than following the source. Raised for an object that would need more than S3's 10,000 parts. |
| `max_concurrency` | `10` | With `verify_checksums: false`, per-transfer concurrency in the `boto3` transfer config. |
| `max_pool_connections` | `50` | HTTP connection pool size for each S3 client. |

`sync` controls what gets mirrored:

| Key | Default | Description |
|-----|---------|-------------|
| `delete_extraneous` | `true` | Delete destination objects that don't exist in the source. |
| `max_delete_percent` | `null` | Hold back a bucket's deletes when they'd remove more than this percentage of its copy, and fail the run. `null` sets no limit. |
| `max_delete_percent_by_bucket` | `{}` | A different limit, or `null` for none, for named buckets. |
| `include_buckets` | `[]` | Mirror only these buckets, without ever listing the source's buckets. Empty means all. |
| `exclude_buckets` | `[]` | Source bucket names to skip entirely. |
| `compare` | `etag` | Copy an existing object when its size or ETag differs (`etag`), or only its size (`size`). |
| `verify_checksums` | `true` | Keep each source ETag and check every copy against the source's MD5. |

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
| `--bucket NAME` | Mirror only this bucket; repeat for more. Replaces `include_buckets`. |
| `--no-delete` | Don't delete destination-only objects, whatever `delete_extraneous` says. |
| `--verify` | Compare both sides and write nothing. Exits 1 on any difference. |
| `--verify-metadata` | Like `--verify`, and compare every object's metadata too. |
| `-q`, `--quiet` | Errors only on the console. |
| `-d`, `--debug` | Verbose output, including every transfer decision. |
| `-l`, `--log-file FILE` | Write a full debug log to a file. The console shows only errors unless `--debug` is also set. |
| `--log-format FORMAT` | `console` (the default), `json`, or `classic` for the banner-style output from before 1.4.0. `S3MIRROR_LOG_FORMAT` sets it too. |
| `--show-config` | Print the effective configuration with the keys redacted, then exit. |
| `--version` | Print the version and exit. |

## Running it on a schedule

For cron or a systemd timer, log to a file and keep the console quiet:

```bash
s3mirror --config /etc/s3mirror.yaml --log-file /var/log/s3mirror.log --quiet
```

s3mirror appends to the log file and starts each run with its start-up block, so you
can tail it or rotate it with the usual tools. It exits `0` when the run finishes
without errors and `1` when anything went wrong, including a bad config or an
endpoint it can't reach. A bad flag or flag value exits `2` before anything runs.
Ctrl+C exits `130`, and `SIGTERM` (from `kill`, `systemctl stop` or `docker stop`)
exits `143`. Either way, transfers already running finish and the rest are dropped.
Alert on any non-zero exit code. Each run ends with a `Run finished` line whose
`result` matches it, with how many buckets there were and how many failed, the
objects copied and deleted, and the bytes copied.

| Mode | Console | Log file | Typical use |
|------|---------|----------|-------------|
| Normal | A line per bucket and the run's result | None | Interactive runs |
| `--debug` | Every decision | None | Troubleshooting |
| `--quiet` | Errors only | None | Minimal cron output |
| `--log-file` | Errors only, unless `--debug` is set | Full debug log | Production automation |

Every line starts with the time in UTC, the level and the component, and warnings
and errors go to standard error. With `--log-format json` each line is a JSON
object instead. Under systemd each line carries its journal priority, so
`journalctl -p warning` picks out the problems.

## Container image

Stable releases are published to
[`ghcr.io/netspeedy/s3mirror`](https://github.com/netspeedy/s3mirror/pkgs/container/s3mirror)
with the tags `latest`, the version (`X.Y.Z`), the minor version (`X.Y`) and the Git
tag (`vX.Y.Z`). Release candidates come out first as `vX.Y.Z-rc.N` and are tagged
only with that and `rc`, so `latest` never points at one. Homebrew only gets stable
releases. Mount the config and pass the same flags:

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

If an object you expected to be copied wasn't, its key, size and ETag already
match, so s3mirror treats it as in sync; a metadata-only change doesn't alter
them. Delete or rename the destination copy to force a copy. If the same object is
copied on every run with a warning that it isn't verified, its source was uploaded
in parts s3mirror can't reproduce; the docs' Troubleshooting page covers it. If
cron output is too noisy, use `--quiet` with `--log-file`. With
`verify_ssl: false`, s3mirror logs one `TLS verification off` warning for that
endpoint in place of `urllib3`'s per-request warnings, but the TLS risk is still
there.

## Development

Install the runtime and development dependencies, then run the checks a pull
request has to pass:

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

The [docs site](https://netspeedy.github.io/s3mirror/) is built with Astro and
Starlight from `website/`, and a pull request has to build it and pass `make
website-check` as well. Its [README](website/README.md) covers the `make website-*`
targets. The pages describe the latest release line; older lines' docs stay up
under `/s3mirror/vX.Y/`. If you change a flag, a config key, a log line or what gets
deleted, update the matching pages in the same change. `tests/test_docs.py` fails
until the CLI reference page lists exactly the flags the parser accepts.

Contributions are welcome. Mirroring tags or storage class, and notes on
particular providers, would be useful. Keep
pull requests focused, run the checks above, and say plainly if a change affects
deletion, safety or compatibility.

## License

Copyright © 2026 [Simon Oakes](https://github.com/soakes). Released under the
[MIT License](LICENSE).

`s3mirror` is an independent community tool and is not affiliated with, endorsed
by, or sponsored by AWS or any of the storage providers it works with.
