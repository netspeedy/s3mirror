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
    ⚠ mp-5.5mib.bin: copied, but its part sizes couldn't be worked out, so the copy isn't verified against the source (source ETag 783ad7bdec566c77c63f48cad4126850-3, copy 293d9a1a8960964eea9c3b66c9572601-3)
```

The summary counts them under `Copied`. That happens when an object was uploaded with parts that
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

`--verify` writes nothing. For each selected bucket it lists both sides and reports keys missing at
the destination, keys only at the destination, and objects whose size or ETag differs, with the
first five keys of each kind (`--debug` and `--log-file` get the rest). A bucket missing at the
destination is reported, never created. ETags are compared only with `compare: etag`, so `--verify`
judges a mirror the way the mirror does. Keys only at the destination count as a difference even
when deletion is off.

`--verify-metadata` does all that, then sends `HeadObject` for every object present on both sides
and compares the metadata s3mirror copies, naming each header that differs. That's two requests per
object, spread across `max_workers`.

```text title="Output"
  Source: 8 objects
  Destination: 8 objects
  ✗ 1 with a different ETag
    - objects/ab/ab87f68371b28954707ebb92afee7ccffb74c6f71ec8fea8a98cf6104289585b (src:c564a2d3f6ff28fe08104ce4a4e8615f != dst:5be96653b58243813f5d1926bfbba2db)

======================================================================
VERIFY SUMMARY
======================================================================
Duration: 0.0s (0s)
Verify: MISMATCH buckets=1 objects=8 missing_buckets=0 missing=0 extra=0 size=0 etag=1 metadata=- errors=0
======================================================================
```

The `Verify:` line is the verdict, with the same fields every time. It's `MATCH` when everything
matched, `MISMATCH` when anything differed, and `INCOMPLETE` when a bucket couldn't be listed in
full or an object's metadata couldn't be read, since a bucket that wasn't checked can't be said to
match. A field shows `-` when that comparison wasn't made. `--verify` exits 0 for `MATCH` and 1
otherwise. Any other verdict is logged as an error, so with `--quiet` the console shows it along
with any failed calls, and nothing at all for a `MATCH`.
