---
title: Verification
description: How s3mirror checks every copy against the source's MD5, which copies it can't verify, and how --verify compares two stores afterwards.
---

s3mirror checks each copy as it makes it, so the destination keeps the source's ETag and holds the
source's bytes, and `--verify` compares the two stores afterwards without writing anything. Both
rely on ETags being MD5s, which they are on most S3-compatible stores and on AWS without SSE-KMS
encryption.

## How a copy is checked

Each copy starts with a `HeadObject` on the source for the object's size, ETag and metadata, then a
`GetObject` that asks for that ETag (`If-Match`), so an object that changes in the meantime fails
the attempt rather than being copied with the wrong metadata. What happens next depends on the
source's ETag.

A plain ETag, 32 hex characters, is the MD5 of the content. s3mirror sends the object in one
`PutObject` with that MD5 as its `Content-MD5`, so the destination refuses anything but the
source's bytes. An object of up to 8 MiB is read into memory and checked against the ETag before
it's sent, so a request that fails partway, on a dropped connection or a 503, is sent again
straight from memory. A bigger one is streamed and hashed on the way through. Either way, s3mirror
then checks the ETag the destination stored, and nothing is written to disk.

A multipart ETag, such as `49e5f00e99ddf05ab80de728a6ce81a1-3`, is the MD5 of the parts' MD5s and
the part count. To give the copy the same ETag, s3mirror uploads it in the same number of parts of
the same size. S3 can't say what part size an object was uploaded with, so s3mirror works it out:
every part but the last has the same size, which narrows it to a range, and within that range it
takes a power-of-two number of MiB if one fits, otherwise the smallest whole number of MiB, never
under S3's 5 MiB minimum. 64 MiB, 512 MiB and the 8 MiB most S3 tools use are all found exactly.
Each part is streamed from a ranged `GetObject` that also asks for the source's ETag. S3 wants a
part's `Content-MD5` before its body, which s3mirror can't know without reading the part first, so
it hashes the part on the way through and checks the ETag the destination gives it, which is the
part's MD5. Once the upload is complete, the copy's ETag has to be the one its parts give.

A part that doesn't arrive is read from the source and sent again, up to three attempts. A copy that
fails any of these checks is retried from the source, up to three attempts in all, and then counted
as an error. A multipart upload that fails is aborted.

## Copies that can't be verified

When the copy's ETag comes out different from the source's, s3mirror keeps the copy, because every
part it sent was checked on arrival, and logs a warning naming the object:

```text title="Output"
2026-12-21T20:06:56Z WARN  copy       Copy not verified | bucket=media key=mp-5.5mib.bin reason=part_sizes_unknown source_etag=8566005f3ace2afd80cb7f21c95ef772-3 copy_etag=ee291b342fe3ca416603c0d54c60ca04-3
```

They count as copied, and the bucket's `Bucket finished` line and the run's `Run finished` line say
how many as `unverified`. That happens when an object was uploaded with parts that
aren't a whole number of MiB, with uneven parts, or with parts smaller than the range allows for
its size. A ten-MiB object in two 5 MiB parts is one: 8 MiB parts fit it too, and the power of two
wins. With `compare: etag`, an object like this is copied again on every run, and `--verify`
reports its ETag as different, because the two ETags can never match.

An object over 5 GiB with a plain ETag is too big for one `PutObject`, so it's copied in parts and
its MD5 is checked against the source's ETag as it streams. Its copy is verified, but it has a
multipart ETag, so the same applies to it.

## Memory

An object of up to 8 MiB is held in memory while it's sent. Everything bigger is streamed, a
multipart one a part at a time, so a worker holds at most 8 MiB plus what's in flight on its
connections, whatever the object's or its parts' size.

## Turning it off

```yaml title="config.yaml"
sync:
  verify_checksums: false
  compare: size
```

For a store whose ETags aren't MD5s, every copy would be refused or fail its check. With
`verify_checksums: false`, s3mirror copies the way it did before 1.2: `boto3`'s managed upload,
multipart from `multipart_threshold` up in `multipart_chunksize` parts with `max_concurrency`
threads each, with the metadata still copied and nothing checked. The copies get s3mirror's own
part sizes, so set `compare: size` as well, as above.

## Checking a mirror

```bash
s3mirror --config config.yaml --verify
s3mirror --config config.yaml --bucket app-data --verify-metadata
```

`--verify` writes nothing. For each selected bucket it walks both sides' listings together, a page
at a time, and reports keys missing at the destination, keys only at the destination, and objects
whose size or ETag differs as it finds them, with the first five keys of each kind (`--debug` and
`--log-file` get the rest). A bucket missing at the
destination is reported, never created. ETags are compared only with `compare: etag`, so `--verify`
judges a mirror the way the mirror does. Keys only at the destination count as a difference even
when deletion is off.

`--verify-metadata` does all that, and sends `HeadObject` for every object present on both sides
as the walk reaches it, comparing the metadata s3mirror copies and naming each header that differs. That's two requests per
object, spread across `max_workers`.

```text title="Output"
2026-12-21T20:06:56Z WARN  verify     Object differs | bucket=backups key=objects/ab/ab00000000000000000000000000000000000000000000000000000000000003 difference=etag source=e5da8d1504b6764d37c317433caebc12 destination=0405ba8550de49d5ec1180472ef9cc64
2026-12-21T20:06:56Z ERROR verify     Bucket differs | bucket=backups missing=0 extra=0 size_differs=0 etag_differs=1
2026-12-21T20:06:56Z INFO  bucket     Bucket finished | result=failed bucket=backups objects=8 duration=0s
2026-12-21T20:06:56Z INFO  verify     Run finished | result=failed buckets=1 failed=1 objects=8 missing_buckets=0 missing=0 extra=0 size_differs=0 etag_differs=1 duration=0s
```

The `Run finished` line is the verdict, with the same fields every time. Its `result` is `success`
when everything matched, and `failed` when anything differed or a bucket couldn't be checked: one
that couldn't be listed in full, or whose objects' metadata couldn't be read, can't be said to
match, though the differences found before its listing failed are still reported. `failed` counts those buckets, and a count is left out when that comparison wasn't made.
`--verify` exits 0 for `success` and 1 otherwise. A bucket that differs gets a `Bucket differs`
error line with its counts, so with `--quiet` the console shows those along with any failed calls,
and nothing at all when everything matched.
