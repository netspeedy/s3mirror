---
title: Troubleshooting
description: What to check when s3mirror can't connect, can't create a bucket, won't copy an object, copies one every run, or deletes more than you expected.
---

Start with `--debug`. It shows the endpoint and region each client uses, every listing with its
object count and sizes, and every copy and deletion decision. [Logging](/s3mirror/reference/logging/)
explains the lines.

## It can't connect

The connection check is a `ListBuckets` call on each side, or a `HeadBucket` for each bucket you've
named, and its failure looks like this:

```text title="Output"
✗ Source connection FAILED
  Error code: InvalidAccessKeyId
  Error message: The AWS Access Key Id you provided does not exist in our records.
  HTTP status: 403
Connection verification failed - aborting
```

The error code is the provider's, so it usually says what's wrong:

- `InvalidAccessKeyId` or `SignatureDoesNotMatch`: the keys are wrong, or are still the placeholder
  defaults because the key was left out of the config and the environment. `--show-config` shows
  what's in use.
- `AccessDenied`: the credential works but can't call `ListBuckets`. s3mirror needs it on both sides,
  even though it only uses the destination's answer to check the connection. A key scoped to a few
  buckets usually can't, so name those buckets with `--bucket` or `include_buckets`, and s3mirror
  checks each with `HeadBucket` instead.
- `AuthorizationHeaderMalformed` or a region error: `region_name` doesn't match what the provider
  expects.

With named buckets, a failure names the bucket. `✗ Source bucket not found: app-dta` is a bucket the
source doesn't have, usually a typo, and `✗ Source bucket app-data can't be checked: ... (403)` or
the same for the destination is a bucket the key isn't allowed to see. Either stops the run before
anything is written.

A failure that isn't an S3 error is logged on one line as `✗ Source connection error:` followed by
the exception, for example a DNS failure, a refused connection or a certificate that doesn't
verify. Check the scheme and port in `endpoint_url`, that this machine can reach it, and
`verify_ssl`. A `CERTIFICATE_VERIFY_FAILED` error means the endpoint's certificate doesn't verify
against the system's trusted CAs, usually because it's self-signed or from a private CA: point
`verify_ssl` at the CA bundle, as [Safety](/s3mirror/how-it-works/safety/#tls) shows. Configs
written for 1.0.4 or earlier often relied on the old `false` default.

## A destination bucket isn't created

```text title="Output"
  ✗ Failed to create bucket: An error occurred (AccessDenied) when calling the CreateBucket operation: Access Denied
  Skipping bucket due to creation failure
```

The bucket is skipped and counted as an error, and the run carries on. Either the destination
credential can't create buckets, or the provider wants them created another way. s3mirror creates
each bucket in the destination's `region_name`, naming it as the location constraint unless it's
`us-east-1`, which is what AWS expects. Some S3-compatible services reject a location constraint
that isn't their own region name, with `InvalidLocationConstraint`; set `region_name` to the name
the provider documents, or create the bucket yourself, and s3mirror will use it.

s3mirror only creates a bucket when `HeadBucket` says it doesn't exist, with a 404. Any other
answer skips the bucket and counts as an error, without trying to create it:

```text title="Output"
  ✗ Failed to check bucket on destination: An error occurred (403) when calling the HeadBucket operation: Forbidden
  Skipping bucket due to HeadBucket failure
```

A 403 means the bucket exists but the destination credential can't see it, usually because it
lacks `s3:ListBucket` on it, or the bucket belongs to another account. Bucket names are global on
AWS, so a 403 for a bucket you expected s3mirror to create means someone else already has that
name; exclude it, or mirror it somewhere else by hand.

## An object isn't copied

If the destination has an object with the same key, size and ETag, s3mirror counts it as in sync
and doesn't copy it again. A change to its metadata alone doesn't change either, and with
`compare: size` nor does a same-size change to its content. Delete or rename the destination copy
to force a copy. [Change detection](/s3mirror/how-it-works/change-detection/) explains why.

If the whole bucket is missing from the run, check that the source credential can see it in
`ListBuckets`, that it's in `include_buckets` or a `--bucket` when you name buckets, and that it
isn't in `exclude_buckets`. The `Excluding` line near the top of the output names the buckets
excluded.

## The same object is copied on every run

```text title="Output"
    ⚠ mp-5.5mib.bin: copied, but its part sizes couldn't be worked out, so the copy isn't verified against the source (source ETag 783ad7bdec566c77c63f48cad4126850-3, copy 293d9a1a8960964eea9c3b66c9572601-3)
```

The source object was uploaded in parts s3mirror can't reproduce, so its copy gets a different
ETag, and with `compare: etag` the next run sees a change. The copy itself is complete; every part
was checked as it arrived. [Verification](/s3mirror/how-it-works/verification/#copies-that-cant-be-verified)
says which uploads cause it. To stop the repeats, set `compare: size`, which also stops same-size
changes being copied, or upload the object again at the source with 8 MiB or another power-of-two
part size.

The same happens to every multipart object with `verify_checksums: false` and `compare: etag`, and
to a single-part object over 5 GiB, which is copied in parts.

## Every copy fails its checks

```text title="Output"
    ✗ Failed to copy logo.svg: the destination's ETag is 3858f62230ac3c915f300c664312c63f, not the source's c6f2a0e87e8c4cdd6d5c4a77a7c4a3b2
      If this store's ETags aren't MD5s of the content, set sync.verify_checksums to false
```

A `BadDigest` from the destination, or an ETag that isn't the source's, on every object means one
of the stores doesn't use the content's MD5 as its ETag, as AWS doesn't for SSE-KMS encrypted
objects. Set `verify_checksums: false` and `compare: size` for that pair of stores. On a single
object now and then, it means the bytes changed on the way; s3mirror already retried it twice, and
the next run tries again.

## A bucket is skipped after a listing failure

```text title="Output"
  Failed to list objects in app-data on the source: An error occurred (AccessDenied) when calling the ListObjectsV2 operation: Access Denied
  Skipping bucket due to listing failure
```

Nothing in the bucket is copied or deleted, the failure is counted as an error, and the run carries
on with the next bucket. An `AccessDenied` means the credential on the side named can see the
bucket but lacks `s3:ListBucket` on it: grant it, or add the bucket to `exclude_buckets` if it
shouldn't be mirrored. A timeout or connection error in that line means the endpoint stopped
answering and botocore's retries ran out; the next run lists the bucket again from the start. [Deletion](/s3mirror/how-it-works/deletion/#when-a-listing-fails) explains why a partial
listing is never used.

## More was deleted than expected

Deletion removes every destination object the source doesn't have, in each mirrored bucket,
including objects someone wrote straight to the destination. The log file, or `--debug`, names each
key with a `✓ Deleted:` line. Check that `source` points at the endpoint and credential you meant,
because a source that's been emptied or swapped is mirrored faithfully, and read
[Deletion](/s3mirror/how-it-works/deletion/). If the destination has versioning on, the deleted
objects can be restored by removing their delete markers.

## The output is too noisy for cron

Use `--log-file`, which sends the full log to a file and leaves only error lines on the console, or
`--quiet` for the same console without a file.

## A run fails with `FATAL ERROR`

An unexpected exception during the run is logged as `FATAL ERROR:` with a traceback and exit code 1.
Config mistakes don't get that far: they're reported as `Error: Invalid config in ...` before
anything connects. A `FATAL ERROR` is something s3mirror didn't expect, so the traceback is worth
keeping, and worth reporting as an issue.
