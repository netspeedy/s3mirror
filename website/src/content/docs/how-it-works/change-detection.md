---
title: Change detection
description: s3mirror copies an object when its key is missing at the destination, or its size or ETag differs, and what that comparison doesn't see.
---

For each bucket, s3mirror lists the objects on both sides a page at a time and walks the two
listings together in key order, looking at three things per object: its key, its size in bytes and
its ETag. As the walk reaches each source object:

| At the destination | What happens |
| --- | --- |
| No object with that key | Copied, logged at debug level as `To copy` with `reason=new` |
| An object with that key and a different size | Copied over it, logged as `To copy` with `reason=size` and both sizes |
| The same key and size, but a different ETag | Copied over it, logged as `To copy` with `reason=etag` and both ETags |
| The same key, size and ETag | Skipped, with no log line |

With `--debug` you can see each decision as the run makes it:

```text title="Output, part of a --debug run"
2026-12-21T20:10:55Z DEBUG copy       To copy | bucket=app-data key=config/settings.json reason=size source_bytes=2382 destination_bytes=2152
2026-12-21T20:10:55Z DEBUG copy       To copy | bucket=app-data key=dists/stable/InRelease reason=etag source=7ed3ca633f61b05d23c5b5c37537c2a4 destination=a0d874a2e680a2b566cb7f01c5dc3d09
2026-12-21T20:10:55Z DEBUG bucket     Listed | bucket=app-data side=destination objects=3 pages=1 size=50.1KiB
2026-12-21T20:10:55Z DEBUG copy       To copy | bucket=app-data key=exports/2026-11-02.csv reason=new size=49.8KiB
2026-12-21T20:10:55Z DEBUG bucket     Listed | bucket=app-data side=source objects=4 pages=1 size=100.1KiB
2026-12-21T20:10:55Z DEBUG bucket     Bucket compared | bucket=app-data objects=4 destination_objects=3 copies=3 deletes=0 size=52.1KiB
```

The fourth source object, `exports/2026-11-01.csv`, matched on both, so it isn't mentioned at all.
Each copy starts as soon as the walk finds it, so the `Copied` lines, left out here, come between
the decisions, and `Bucket compared` comes once both listings and every copy have finished.

## Why ETags work here

An S3 ETag is usually the MD5 of the object's content, or for a multipart upload the MD5 of its
parts' MD5s followed by `-` and the part count. Two copies of the same bytes only get the same ETag
if they were uploaded the same way, which is why comparing ETags between stores is normally
unreliable. s3mirror makes it reliable by copying each object the way the source holds it: a
plain object in one PUT, a multipart object in the same number of parts of the same size.
[Verification](/s3mirror/how-it-works/verification/) explains how, and the cases where it can't.

So an ETag that differs means the content changed. That catches what a size comparison misses: a
release file rewritten with the same length, a small JSON state file updated in place, a
fixed-width export regenerated with new values.

## Comparing sizes only

```yaml title="config.yaml"
sync:
  compare: size
```

With `compare: size`, an object is copied only when its key is missing or its size differs, so a
same-size change never reaches the destination. Use it for stores whose ETags never match between
copies, such as AWS buckets with SSE-KMS encryption, where the ETag isn't an MD5, together with
`verify_checksums: false`. With `verify_checksums: false` and `compare: etag`, every multipart
object would be copied again on every run, because s3mirror then uploads with its own part sizes.

## What it doesn't compare

Change detection only uses what a listing returns, so it never sees:

- metadata, including `Content-Type`, `Cache-Control` and user metadata
- tags
- ACLs and object ownership
- storage class
- server-side encryption settings
- Object Lock retention and legal holds
- older versions, in a versioned source bucket

Metadata is copied with every object, so a copy made for a new or changed object carries it. But a
change to an object's metadata alone, with the content left as it was, keeps the same size and
ETag, so it isn't copied. `--verify-metadata` finds it, and removing the destination copy makes the
next run copy it again with its metadata.

Tags, ACLs, storage class, encryption and retention aren't copied at all: the destination applies
its own defaults.

`ListObjectsV2` returns only the current version of each key, so a versioned source is mirrored as
its latest state. Delete markers and noncurrent versions aren't copied.

## Forcing a copy

To make s3mirror copy an object again, remove it from the destination, or rename it there, and run
again. It will then count as a new file.

## Why it works like this

Comparing listings is cheap. Listing a bucket returns up to a thousand keys, sizes and ETags per
request, so a bucket of a million objects that's already in sync costs about a thousand requests
per side, and no object is read.

:::note[Upgrading from 1.1 or earlier]
Earlier releases compared sizes only and uploaded with their own part sizes. On the first run with
`compare: etag`, anything they copied as a multipart upload, by default every object of 8 MiB or
more, has a different ETag from its source and is copied again, once. Set `compare: size` if you'd
rather not.
:::
