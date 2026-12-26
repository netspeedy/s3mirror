---
title: Deletion
description: Which destination objects s3mirror deletes, when it deletes them, how to turn it off, and why a failed listing means nothing is deleted.
---

With deletion on, s3mirror deletes every object in a mirrored destination bucket whose key isn't in
the matching source bucket. That's what makes the destination a mirror rather than an accumulating
copy, and it's on by default: `delete_extraneous` is `true` unless your config says otherwise.

## What gets deleted

Deletion works bucket by bucket, and only on the buckets s3mirror is mirroring in that run:

- In a bucket that exists on both sides, any destination key the source doesn't have is deleted,
  whatever it is and whoever wrote it. An object someone uploaded straight to the destination is
  deleted on the next run.
- Buckets that exist only at the destination are left alone. s3mirror never lists the destination's
  buckets beyond the connection check, so it never looks inside them.
- Buckets named in `exclude_buckets` are skipped on both sides, so their destination copies are left
  alone too.
- With `--bucket` or `include_buckets`, only the named buckets are mirrored, so deletion only
  happens in those.
- Buckets themselves are never deleted, even when the source bucket has gone.

Deletion compares keys only. An object whose key exists on both sides is never deleted, though it
may be overwritten if its size or ETag differs. And it only ever works from two complete listings: if either
side's listing fails, nothing in that bucket is deleted, as [below](#when-a-listing-fails)
explains.

## When it happens

Within each bucket, the deletions run after the copies, once both listings are complete and every
copy has finished. Until then s3mirror holds the keys to delete in memory, which is the one part of
a run whose memory grows with what it finds. The deletions run even if some copies failed, or
couldn't be verified against the source. They use the same number of workers as the copies,
`max_workers`. `--verify` and `--verify-metadata` never delete anything.

At the normal log level a run only reports how many objects each bucket deleted:

```text title="Output"
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=success bucket=app-data objects=4 copied=0 deleted=1 size=0B duration=0s
```

`--debug` lists each key it's about to delete and then each key as it goes, and `--log-file` always
writes those lines to the file, so keep a log of runs that can delete.

## Turning it off

For one run, pass `--no-delete`. It wins over the config whatever `delete_extraneous` says:

```bash
s3mirror --config config.yaml --no-delete
```

To turn it off for good, set it in the config:

```yaml title="config.yaml"
sync:
  delete_extraneous: false
```

The value has to be `true` or `false`: a real boolean, such as YAML's bare `false` or JSON's
`false`, or the string `"true"` or `"false"` in any case. Anything else, such as `"no"` in quotes,
`0` or an empty value, stops s3mirror with a config error and exit code 1 before it connects, so a
value it can't read never leaves deletion on by accident. Up to and including 1.0.4 the value was
only tested for truth, and a quoted `"false"` left deletion on.

## Limiting how much one run deletes

A mirror follows its source, so a source bucket emptied by mistake, or by someone with its keys, is
emptied at the destination on the next run. If the destination is your backup copy, set a limit:

```yaml title="config.yaml"
sync:
  max_delete_percent: 25
  max_delete_percent_by_bucket:
    scratch-uploads: null
```

A bucket whose deletes would remove more than that percentage of the objects at the destination gets
none of them that run. Its copies still happen, the bucket finishes as failed and the run exits 1,
so a scheduled run alerts you:

```text title="Output"
2026-12-21T20:06:55Z ERROR bucket     Deletes held back | bucket=backups deletes=3 objects=4 limit=25% error="over the delete limit" hint="if they should go, run once with --max-delete-percent 100"
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=failed bucket=backups objects=1 copied=0 deleted=0 size=0B errors=1 duration=0s
```

The run after it holds them back again, until the source has its objects back or you let the deletes
through. If they should go, run once with `--max-delete-percent 100`, which replaces every limit for
that run. Give a bucket whose objects come and go by design, such as one that expires its uploads
after a day, its own limit in `max_delete_percent_by_bucket`, or `null` for none. With no limit set,
which is the default, every extraneous object is deleted, as a mirror should.

## Versioned destinations

s3mirror deletes with a plain `DeleteObject` and no version ID. In a destination bucket with
versioning enabled, that adds a delete marker and keeps the object's earlier versions, so a deletion
can be undone by removing the marker. In an unversioned bucket the object is gone. If you want a way
back from an unwanted deletion, turn versioning on at the destination, with a lifecycle rule to
expire noncurrent versions so they don't pile up.

## When a listing fails

If listing a bucket's objects fails on either side, s3mirror stops comparing that bucket and
deletes nothing in it. That holds whether the listing fails on its first page or partway through a
large bucket, and whether the cause is an S3 error, such as a credential without `s3:ListBucket` on
that bucket, or a timeout or dropped connection that outlasted botocore's retries. A partial listing
is never used for deletion, because the keys it didn't reach would look as if the source no longer
had them.

Copies start while the listings are still being read, so the objects s3mirror had already found to
copy before the failure are copied, which the next run would do anyway. Nothing past the point where
the listing failed is touched.

A listing whose keys don't come back in UTF-8 binary order, the order S3 specifies, fails the same
way. s3mirror walks both sides' listings together in that order, and can't tell what's missing from
one that isn't. The line names the key that came out of order and the one before it:

```text title="Output"
2026-12-21T20:06:55Z ERROR bucket     Listing failed | bucket=app-data side=destination listed=2 error="keys out of order" key=exports/2026-11-01.csv after=exports/2026-11-02.csv
```

The skipped bucket counts as an error, so the run carries on with the other buckets, then finishes
as failed and exits 1. This is what it looks like when the source credential can't list one bucket:

```text title="Output"
2026-12-21T20:06:55Z ERROR bucket     Listing failed | bucket=app-data side=source listed=0 status_code=403 error="An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied"
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=failed bucket=app-data copied=0 deleted=0 size=0B errors=1 duration=0s
```

`listed` is how many objects that side's listing got through before it stopped. A bucket that
keeps failing is skipped on every run until the credential can list it, so grant `s3:ListBucket` on
it, or add it to `exclude_buckets` if it shouldn't be mirrored.

The same goes for the source's bucket list. If the second `ListBuckets` call, after the connection
check, fails, no bucket is mirrored and the run exits 1.

:::caution[Releases up to 1.0.4 deleted on a failed listing]
Up to and including 1.0.4, a failed listing was treated as an empty bucket and wasn't counted as an
error. A failed source listing with deletion on deleted every object in the destination bucket, or,
if it failed partway, every object the listing hadn't reached, and the run still exited 0. If you run one of those
releases, upgrade, or run with `--no-delete` until you can.
:::
