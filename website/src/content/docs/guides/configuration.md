---
title: Configuration
description: Write the config file, from both endpoints to exclusions and tuning, and check what s3mirror will actually use.
---

s3mirror reads one config file, in YAML or JSON, with four sections: `source`, `destination`,
`performance` and `sync`. You pass it with `--config`; there's no default path. Each side's
endpoint and keys can also come from [environment variables](#keys-from-the-environment), which
win over the file. Without either, s3mirror runs with built-in placeholders that point at
`s3.source.example.com` and fail the connection check. [Config keys](/s3mirror/reference/configuration/)
lists every key with its default; this page is about putting a file together.

## The file format

The format comes from the extension: `.yaml` or `.yml` is read as YAML, `.json` as JSON. Anything
else stops with `Error: Unsupported config format. Use .yaml, .yml or .json` and exit code 1. The file has
to hold a mapping at the top level. An empty YAML file is read as an empty mapping, which leaves
every default in place, placeholders included.

The same config in JSON:

```json title="config.json"
{
  "source": {
    "endpoint_url": "https://s3.source.example.com",
    "aws_access_key_id": "SOURCE_ACCESS_KEY",
    "aws_secret_access_key": "SOURCE_SECRET_KEY",
    "verify_ssl": true
  },
  "destination": {
    "endpoint_url": "https://s3.destination.example.com",
    "aws_access_key_id": "DEST_ACCESS_KEY",
    "aws_secret_access_key": "DEST_SECRET_KEY",
    "verify_ssl": true
  }
}
```

## How your file is merged

s3mirror starts from its defaults and merges your file over them one section at a time. Within a
section, a key you set replaces the default and a key you leave out keeps it. So this sets
`max_workers` and leaves the other four `performance` keys at their defaults:

```yaml
performance:
  max_workers: 8
```

The merge goes one level deep, and then the result is checked. A section or key s3mirror doesn't
know, such as a misspelt `delete_extranous`, or a value of the wrong type stops it before it
connects, with exit code 1 and every problem listed, so a typo can't quietly leave deletion on.
Run `--show-config` after any change to see what s3mirror will really use:

```bash
s3mirror --config config.yaml --show-config
```

It prints the merged configuration as JSON, with `"false"` and `"true"` strings read as booleans,
after `--workers` and `--no-delete` are applied, with both secret keys replaced by
`***REDACTED***` and the access key IDs shortened to their first and last four characters, and
exits 0 without connecting to anything. A value s3mirror can't read is
reported as a config error instead, with exit code 1.

## The two endpoints

`source` and `destination` take the same five keys. `endpoint_url` is the service's S3 API address,
including the scheme and any port:

```yaml title="config.yaml"
source:
  endpoint_url: "https://s3.eu-west-2.amazonaws.com"
  aws_access_key_id: "SOURCE_ACCESS_KEY"
  aws_secret_access_key: "SOURCE_SECRET_KEY"
  region_name: "eu-west-2"
  verify_ssl: true

destination:
  endpoint_url: "https://minio.internal.example:9000"
  aws_access_key_id: "DEST_ACCESS_KEY"
  aws_secret_access_key: "DEST_SECRET_KEY"
  verify_ssl: "/etc/ssl/certs/internal-ca.pem"
```

`region_name` defaults to `us-east-1`. Many S3-compatible services ignore it, but it's part of every
request signature, so set it to whatever region the provider tells you to use. On AWS, use the
regional endpoint and the matching region. The destination's `region_name` is also where s3mirror
creates any bucket that's missing there: outside `us-east-1` it's sent as the bucket's location
constraint, as AWS requires.

s3mirror uses path-style addressing for both endpoints, so the endpoint URL is the service's root,
never a bucket's own hostname.

The keys are passed to `boto3` exactly as written. If you leave one out and no environment variable
sets it, its placeholder default stays and the connection check fails. If you set both keys on a side to `null`, `boto3` falls back
to its usual credential chain for that client (environment variables, `~/.aws/credentials`, an
instance role). The chain is the same for both sides, so that only makes sense for one of them.
Setting just one of the pair to `null` is a config error.

`verify_ssl` defaults to `true`, which checks the endpoint's certificate against the system's
trusted CAs. For a private CA or a self-signed certificate, set it to the path of the CA bundle, as
the destination above does; [Safety](/s3mirror/how-it-works/safety/#tls) explains when `false` is
acceptable.

## Keys from the environment

To keep keys out of the file, leave them out and set them in the environment. These six variables
win over the file:

```bash
export S3MIRROR_SOURCE_ENDPOINT_URL="https://s3.source.example.com"
export S3MIRROR_SOURCE_ACCESS_KEY_ID="SOURCE_ACCESS_KEY"
export S3MIRROR_SOURCE_SECRET_ACCESS_KEY="SOURCE_SECRET_KEY"
export S3MIRROR_DESTINATION_ENDPOINT_URL="https://s3.destination.example.com"
export S3MIRROR_DESTINATION_ACCESS_KEY_ID="DEST_ACCESS_KEY"
export S3MIRROR_DESTINATION_SECRET_ACCESS_KEY="DEST_SECRET_KEY"
```

In Kubernetes, put them in a Secret and load it into the container with `envFrom`. The file then
holds only what isn't secret, and can be a ConfigMap. A variable that's set but empty, as a Secret
missing a key can leave it, stops s3mirror with a config error naming the variable, rather than
falling back to the file. `--show-config` shows the result with the keys redacted, so you can check
what was picked up.

## Choosing what's mirrored

Every source bucket the source credential can list is mirrored, under the same name, unless you
name the ones you want or exclude some:

```yaml
sync:
  include_buckets:
    - app-data
    - media-assets
  exclude_buckets:
    - scratch-bucket
    - temporary-exports
```

With `include_buckets`, only those buckets are mirrored, in that order, and `--bucket NAME`, which
you can repeat, replaces the list for one run. s3mirror never calls `ListBuckets` then: it checks
each named bucket with `HeadBucket` on both sides, so a key that can only see those buckets is
enough. A named bucket that isn't on the source, or that either side refuses to show, stops the
run before anything is written, so a misspelt name can't go unnoticed.

Names must match exactly; there are no patterns or prefixes. Both lists have to be lists, even for
one bucket, and a plain string is a config error. Excluded buckets are skipped on both sides, so
their destination copies are neither updated nor deleted from, and exclusion wins over a named
bucket. The run logs `Excluding 2 bucket(s): scratch-bucket, temporary-exports` when any of them
are on the source.

There's no way to mirror only part of a bucket, or to rename a bucket on the way across.

## Change detection and checks

```yaml
sync:
  compare: etag
  verify_checksums: true
```

Those are the defaults. An object already at the destination is copied again when its size or
ETag differs, and every copy keeps the source's ETag and is checked against the source's MD5. For
a store whose ETags aren't MD5s, such as AWS with SSE-KMS encryption, set both to their
alternatives, `compare: size` and `verify_checksums: false`.
[Change detection](/s3mirror/how-it-works/change-detection/) and
[Verification](/s3mirror/how-it-works/verification/) explain what each one does.

## Deletion

```yaml
sync:
  delete_extraneous: false
```

`delete_extraneous` defaults to `true`, so leave it out and runs delete destination objects the
source doesn't have. A bare `false` and a quoted `"false"` both turn it off, and a value that's
neither true nor false, such as `0` or `"no"`, stops s3mirror with a config error rather than being
guessed at. `--no-delete` turns deletion off for one run whatever the file says. Read
[Deletion](/s3mirror/how-it-works/deletion/) before you leave it on.

## Tuning

The defaults copy 20 objects at once and keep up to 50 connections open per endpoint. Each object
is copied the way the source holds it, so its part size comes from the source, and the other three
settings only apply where s3mirror chooses the part size itself, mostly with
`verify_checksums: false`:

```yaml
performance:
  max_workers: 20
  multipart_threshold: 8388608
  multipart_chunksize: 8388608
  max_concurrency: 10
  max_pool_connections: 50
```

All five are whole numbers of at least 1; sizes are in bytes. Some starting points:

- Many small objects: raise `max_workers`, and raise `max_pool_connections` with it so each worker
  can keep a connection.
- A few very large objects: each one is copied a part at a time, so they go faster side by side
  than one after another; keep `max_workers` at least as high as the number of them.
- A rate-limited or shared endpoint: lower `max_workers`, or pass `--workers` for one run.
- Memory: each worker copying a multipart object holds one of its parts in memory, at the size the
  source uploaded it with. With 20 workers all on objects in 512 MiB parts, that's about 10 GiB.
  Lower `max_workers` on a small machine, or for a bucket of large multipart objects.
- Where s3mirror chooses the part size, S3's limit of 10,000 parts per upload means about 78 GiB
  at the default 8 MiB, so for a larger object it raises the part size to the smallest whole
  number of MiB that fits: a 100 GiB object goes up in 11 MiB parts, a 1 TiB one in 105 MiB parts.
  With `verify_checksums: false`, each upload can also hold up to `max_concurrency` parts in memory
  at once.

## Several mirrors

One config file describes one source and one destination. For several pairs, write one file per
pair and run s3mirror once for each, one after another, so they don't compete for bandwidth. Give
each its own `--log-file`.
