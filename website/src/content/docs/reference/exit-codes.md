---
title: Exit codes
description: What s3mirror's exit codes 0, 1, 2, 130 and 143 mean, and what produces each.
---

s3mirror exits with one of five codes, so a scheduler or script can tell a clean run from one that
needs attention:

| Code | Meaning |
| --- | --- |
| `0` | The run finished and counted no errors, `--verify` found everything matching, or `--show-config`, `--version` or `--help` |
| `1` | The run counted errors, `--verify` found a difference, it couldn't connect, couldn't read its config or hit an unexpected error |
| `2` | A bad flag or flag value |
| `130` | Interrupted with Ctrl+C (`SIGINT`) |
| `143` | Stopped with `SIGTERM`, from `kill`, `systemctl stop` or `docker stop` |

## 0

The run went through every bucket and counted no errors. That includes runs that did nothing: every
bucket already in sync, or `No buckets to mirror` because the source has none or they're all
excluded. Copies that couldn't be verified against the source don't change it; the `Run finished`
line counts them as `unverified`. Its `result` is `success` for a run that exits 0.

With `--verify` or `--verify-metadata`, 0 means every selected bucket was checked in full and
nothing differed.

`--show-config`, `--version` and `--help` also exit 0, without connecting to anything.

## 1

The run counted at least one error, which is one of:

- an object that failed to copy, including one whose copy failed its checks on all three attempts
- an object that failed to delete
- a destination bucket that `HeadBucket` couldn't check, other than a 404 for a missing one, or
  that couldn't be created, so the bucket was skipped
- a bucket whose objects couldn't be listed in full, or in key order, on either side, so nothing in
  it was deleted and only the copies found before the listing failed were made
- the source's bucket list, if it couldn't be read again after the connection check, in which case
  no bucket is mirrored

These don't stop the run: it finishes every bucket it can, each of these buckets finishes with
`result=failed`, and the run logs `Run finished` with `result=failed` and exits 1.

With `--verify` or `--verify-metadata`, it exits 1 when anything differs, a bucket is missing at
the destination, or a bucket or object couldn't be checked.

It also exits 1, without changing anything, when:

- the connection check fails on either side (`Connection failed`), including a named bucket that
  isn't on the source (`Bucket not found`) or that either side refuses to show
  (`Bucket check failed`)
- the config file is missing, has an unsupported extension, doesn't parse, isn't a mapping at the
  top level, or has a section, key or value s3mirror can't use, or an `S3MIRROR_*` variable holds
  a value it can't use, each logged as a `Config unusable` error
- the log file can't be opened, for example because its directory doesn't exist, logged as a
  `Log file unusable` error

And it exits 1 part-way through when something unexpected goes wrong, logged as `Unexpected error`
with a traceback.

## 2

A flag s3mirror doesn't know, a flag missing its value, an empty `--bucket`, a `--workers` value
that isn't a whole number of at least 1, or a `--log-format` other than `console` or `json` (the
retired `classic` runs, with a warning). It prints usage and the problem to standard error and
exits before reading the config.

## 130 and 143

Ctrl+C, or `SIGINT` from anything else, exits 130, and `SIGTERM` exits 143, which is 128 plus the
signal's number, as a shell would report it. Both stop the run the same way. s3mirror stops
queuing work: if objects are being copied or deleted, it drops the ones still queued for the
current bucket, logs a `Stopping` warning, and lets those finish, so none is cut off halfway. Then
the bucket finishes with `result=stopped`, s3mirror logs `Stopped` with the signal's name and a
`Run finished` line with `result=stopped`, and exits. The remaining buckets aren't touched.

The transfers already running are at most `max_workers` objects, but a large one can take a while.
A second Ctrl+C or `SIGTERM` stops at once, logging `Stopping now` and nothing after it, with the
same exit code.

## Killed by a signal

`SIGKILL`, or a signal s3mirror doesn't handle such as `SIGHUP`, ends it at once, mid-transfer and
without a `Run finished` line, and a shell reports 128 plus the signal's number: 137 for `SIGKILL`. That's what
happens when `docker stop` or systemd runs out of patience after a `SIGTERM`;
[Container](/s3mirror/guides/container/#stopping-it) has the timeouts.

Whichever way it stops, the next run picks up where this one stopped. An object whose upload was cut off never
appears at the destination, so it's copied again in full. An interrupted multipart upload can leave
its uploaded parts behind, though, and some providers keep and charge for those until they're
aborted, so a lifecycle rule that removes incomplete multipart uploads is worth having at the
destination.
