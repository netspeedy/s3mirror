---
title: Config keys
description: Every key in s3mirror's four config sections, with its default and what reads it.
---

The config file is YAML (`.yaml`, `.yml`) or JSON (`.json`) with four sections. Your file is merged
over the defaults one section at a time, so you only need the keys you want to change, and
`--show-config` prints the result. [Configuration](/s3mirror/guides/configuration/) explains the
merge and walks through building a file.

This file sets every key:

```yaml title="config.yaml"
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

Every value is checked when the file is loaded. A section or key s3mirror doesn't know, a section
that isn't a mapping, or a value of the wrong type stops it before it connects, with exit code 1
and an error line on standard error for each problem:

```text title="Output"
2026-12-21T20:11:20Z ERROR sync       Config unusable | file=config.yaml error="sync.delete_extranous isn't a config key; did you mean sync.delete_extraneous?"
2026-12-21T20:11:20Z ERROR sync       Config unusable | file=config.yaml error="performance.max_workers must be a whole number of at least 1, not '20'"
```

The notes below say what each key accepts.

## `source` and `destination`

Both sections take the same keys. Each one configures one `boto3` S3 client.

| Key | Default | Description |
| --- | --- | --- |
| `endpoint_url` | `https://s3.source.example.com`, `https://s3.destination.example.com` | The S3 API endpoint, starting with `http://` or `https://`, with any port. Requests use path-style addressing against it. `null` uses AWS's own endpoint for `region_name`. |
| `aws_access_key_id` | `SOURCE_ACCESS_KEY`, `DEST_ACCESS_KEY` | Access key for the endpoint. Debug output and `--show-config` show only its first and last four characters, or `***` if it's shorter than 20. |
| `aws_secret_access_key` | `SOURCE_SECRET_KEY`, `DEST_SECRET_KEY` | Secret key for the endpoint. Never logged, and redacted by `--show-config`. |
| `region_name` | `us-east-1` | Region used to sign requests, and on the destination, the region missing buckets are created in. Many non-AWS services ignore it but still need one. |
| `verify_ssl` | `true` | TLS certificate verification, passed to `boto3` as `verify`: `true`, `false` (or those as strings, in any case), or the path to a CA bundle file or directory that exists. |

The defaults are placeholders, so a working config sets at least the endpoint and both keys on each
side. Each of the first four keys is a string, or `null`. With both keys on a side set to `null`,
`boto3` uses its own credential chain for that client; setting only one of them to `null` is a
config error.

When `verify_ssl` is `false` on a side, s3mirror logs one warning saying so for that endpoint and
turns off `urllib3`'s per-request insecure-request warnings. Up to 1.0.4 the default was `false`;
[Safety](/s3mirror/how-it-works/safety/#tls) has what that means for an existing config.

## Environment variables

These set a side's endpoint and keys, and win over the config file and the defaults:

| Variable | Sets |
| --- | --- |
| `S3MIRROR_SOURCE_ENDPOINT_URL` | `source.endpoint_url` |
| `S3MIRROR_SOURCE_ACCESS_KEY_ID` | `source.aws_access_key_id` |
| `S3MIRROR_SOURCE_SECRET_ACCESS_KEY` | `source.aws_secret_access_key` |
| `S3MIRROR_DESTINATION_ENDPOINT_URL` | `destination.endpoint_url` |
| `S3MIRROR_DESTINATION_ACCESS_KEY_ID` | `destination.aws_access_key_id` |
| `S3MIRROR_DESTINATION_SECRET_ACCESS_KEY` | `destination.aws_secret_access_key` |

Their values are checked like the keys they set, and a problem names the variable, such as
`S3MIRROR_SOURCE_ENDPOINT_URL must be a URL starting with http:// or https://`. A variable that's
set but empty is a config error rather than a fallback to the file, so a missing secret can't send
s3mirror to the wrong place with the wrong key. They're redacted by `--show-config` and in debug
output like the file's values. Only these six exist; everything else comes from the file.

## `performance`

| Key | Default | Description |
| --- | --- | --- |
| `max_workers` | `20` | Objects copied at the same time within a bucket, and later objects deleted or compared. `--workers` overrides it. |
| `multipart_threshold` | `8388608` (8 MiB) | With `verify_checksums: false`, the size in bytes from which an object is uploaded as a multipart upload. |
| `multipart_chunksize` | `8388608` (8 MiB) | Size in bytes of each part when s3mirror chooses the part size: with `verify_checksums: false`, and otherwise for an object whose source part size can't be worked out or a single-part object over 5 GiB. For an object that would need more than S3's 10,000 parts, about 78 GiB at the default, s3mirror uses the smallest whole number of MiB that fits. Kept between 5 MiB and 5 GiB, S3's limits. |
| `max_concurrency` | `10` | With `verify_checksums: false`, the threads each object's upload can use for its parts. |
| `max_pool_connections` | `50` | HTTP connections each client keeps open. Applies to the source and destination clients separately. |

All five must be whole numbers of at least 1. A quoted number such as `"20"`, a fraction or `0` is a
config error.

## `sync`

| Key | Default | Description |
| --- | --- | --- |
| `delete_extraneous` | `true` | Delete destination objects whose keys the source bucket doesn't have. `--no-delete` sets it to `false` for one run. |
| `max_delete_percent` | `null` | Hold back a bucket's deletes when they'd remove more than this percentage of the objects at the destination. `null` sets no limit. `--max-delete-percent` replaces it, and the per-bucket limits, for one run. |
| `max_delete_percent_by_bucket` | `{}` | A different limit for named buckets, or `null` for none, in place of `max_delete_percent`. |
| `include_buckets` | `[]` | Mirror only these buckets. Empty mirrors every source bucket. Exact names only. `--bucket` replaces it for one run. |
| `exclude_buckets` | `[]` | Source bucket names to skip entirely, on both sides. Exact names only, and it wins over `include_buckets`. |
| `compare` | `etag` | How a source object that's already at the destination is judged changed: `etag` copies it when its size or ETag differs, `size` only when its size does. |
| `verify_checksums` | `true` | Copy so the destination keeps each object's ETag, and check every copy against the source's MD5. Turn it off for a store whose ETags aren't MD5s. |

`delete_extraneous` and `verify_checksums` must be `true` or `false`, as a boolean or as a string
in any case; anything else, `0`, `"no"` and `null` included, is a config error. The bucket lists
must be lists of bucket names, so a single name written as a plain string is a config error rather
than a list of its characters. `max_delete_percent` and each limit in `max_delete_percent_by_bucket` are a
whole number from 1 to 100, or `null`. `compare` is `etag` or `size`, in any case.

With `include_buckets` set, s3mirror never calls `ListBuckets`. It checks each named bucket with
`HeadBucket` on both sides, so a key that can only see those buckets is enough, and a named bucket
that isn't on the source stops the run before anything is written.

`compare: etag` relies on copies keeping the source's ETag, which they do with `verify_checksums`
on. With it off, a copied multipart object gets s3mirror's own part sizes and a different ETag, so
pair it with `compare: size`, or every multipart object is copied again on every run.
[Change detection](/s3mirror/how-it-works/change-detection/) and
[Verification](/s3mirror/how-it-works/verification/) explain both settings.

## Not configurable

These are fixed in the code:

- Signature Version 4 and path-style addressing for both clients
- botocore's adaptive retry mode, with up to three retries per request, and three attempts at each
  part and each object copy
- TCP keepalive on every connection
- botocore's own CRC checksums are sent and checked only where S3 requires them; Content-MD5 and
  the destination's ETags do the integrity checking, and the destination's request bodies go
  unsigned
- no prefix, key or object filters, and no bucket renaming
- the metadata copied is fixed (Content-Type, Content-Encoding, Content-Disposition,
  Content-Language, Cache-Control, Expires, the website redirect and user metadata), and there's
  no way to set storage class, tags, ACLs or encryption on copied objects
