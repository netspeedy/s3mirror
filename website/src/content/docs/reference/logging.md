---
title: Logging
description: Where s3mirror's output goes for each combination of flags, the line format, JSON and the journal, and what each line means.
---

s3mirror logs to the console, and to a file as well when you pass `--log-file`. Info and debug
lines go to standard output, warnings and errors to standard error. How much the console shows
depends on the flags; the file always gets everything.

## Console level

| Flags | Console shows |
| --- | --- |
| none | Info and above: the `Run started` line, the connection checks, a line per bucket and the run's result |
| `--debug` | Everything, debug included |
| `--quiet` | Errors only |
| `--quiet --debug` | Errors only |
| `--log-file` | Info and above, as with no flags |
| `--log-file --debug` | Everything |
| `--log-file --quiet` | Errors only |

`--quiet` wins over `--debug`. Two things aren't log lines: the usage message for a bad flag, which
goes to standard error, and the configuration `--show-config` prints.

## The line format

Each line starts with the time in UTC, the level and the component, then says what happened, with
its details as `key=value` fields after a `|`:

```text title="Output"
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=success bucket=app-data objects=4 copied=3 deleted=0 size=100.8KiB duration=0s
```

The level is `DEBUG`, `INFO`, `WARN` or `ERROR`. The level and the component are padded, so what
follows lines up. The event, `Bucket finished` here, is always worded the same, so you can grep for
it, and a field's value is quoted only when it holds a space, a quote or `=`. Sizes are in powers of
1024 (`KiB`, `MiB`, `GiB`), durations look like `42s`, `5m29s` or `1h12m`, and counts are plain
numbers. A record that runs over several lines, such as a traceback, has the prefix on every line.

| Component | Lines |
| --- | --- |
| `sync` | A mirror run as a whole: how it started, the connection checks, signals and its result |
| `verify` | The same for a `--verify` run, and the differences it finds |
| `bucket` | Each bucket: creating it, listing it, held-back deletes and the line it finishes with |
| `copy` | Each object copied, retried, or copied without being verified |
| `delete` | Each object deleted, or that couldn't be |
| `s3` | Warnings from botocore and urllib3 themselves |

## The `Run started` line

A run starts with one line giving its version and the settings it runs with:

```text title="Output"
2026-12-21T20:06:55Z INFO  sync       Run started | version=1.4.1 build=1.4.1 source=http://127.0.0.1:9000 destination=http://127.0.0.1:9001 buckets="all on the source" workers=20 delete_limit=25% compare=etag verify=checksums
```

`version` and `build` both name the release. `buckets` is how many buckets you named with
`--bucket` or `include_buckets`, less any you excluded, or `all on the source`. `delete_limit` is
`max_delete_percent`, with any per-bucket limits in brackets after it, `none` when there's no limit,
or `deletes off` with `--no-delete` or `delete_extraneous: false`. `verify` is `checksums` when each
copy is checked against the source's ETag and `off` with `verify_checksums: false`. A `--verify`
run logs the line under the `verify` component, leaves out `delete_limit` and `compare`, and its
`verify` says what it compares, such as `keys, sizes and ETags`.

## What each line means

Every bucket ends with one `Bucket finished` line, and every run that got as far as its
`Run started` line ends with one `Run finished` line, both at info whatever happened. When something failed, an
error line saying what comes first.

| Level | Event | Fields |
| --- | --- | --- |
| Info | `Run started` | `version`, `build` and the run's settings, as above |
| Info | `Source connected`, `Destination connected` | `buckets` on that side, or with named buckets, `named` and, on the destination, `present` |
| Info | `Buckets excluded` | `count` and `names` of the source's buckets that `exclude_buckets` left out |
| Info | `Bucket created` | `bucket`, and the `region` it was created in |
| Info | `Bucket finished` | `result`, `bucket`, `objects` on the source, then for a mirror `copied`, `deleted` and the `size` copied, then `errors` and `unverified` when there were any, and `duration` |
| Info | `Run finished` | `result`, the number of `buckets` and how many `failed`, then the run's totals, and `duration` |
| Warning | `TLS verification off` | `side`, once for each endpoint with `verify_ssl: false` |
| Warning | `No buckets to mirror`, `No buckets to verify` | |
| Warning | `Copy retry`, `Part retry` | `bucket`, `key`, the `part` for a part, the `attempt` coming up, the `wait` before it and the `error` |
| Warning | `Copy not verified` | `reason` (`part_sizes_unknown` or `etag_not_md5`), `source_etag` and `copy_etag` |
| Warning | `Copy has a multipart ETag` | An object over 5 GiB whose content matched the source's MD5 |
| Warning | `Expires not copied` | An `Expires` header that isn't a date |
| Warning | `Upload abort failed` | A failed multipart upload that couldn't be aborted |
| Warning | `Object differs` | With `--verify`, the first five keys of each kind of `difference`: `missing`, `extra`, `size`, `etag` or `metadata`. The rest are debug lines |
| Warning | `Stopping`, `Stopping now` | The `signal` that's stopping the run |
| Error | `Config unusable` | The config `file` and one `error` per problem |
| Error | `Log file unusable` | The `path` given to `--log-file` and the `error` opening it |
| Error | `Connection failed` | The `side`, its `status_code` if it answered, and the `error` |
| Error | `Bucket not found`, `Bucket check failed` | A named bucket the source doesn't have, or a `HeadBucket` that answered neither yes nor a clean 404 |
| Error | `Listing buckets failed`, `Listing failed` | A bucket list, or one bucket's object listing on one `side`, that didn't finish or came back out of key order |
| Error | `Bucket create failed` | |
| Error | `Copy failed`, `Delete failed` | The object's `key` and the `error`. A failed copy has a `hint` when the store's ETags may not be MD5s |
| Error | `Deletes held back` | The `deletes` over the `limit`, out of the `objects` at the destination, and the `error` |
| Error | `Metadata read failed` | With `--verify-metadata` |
| Error | `Bucket missing` | With `--verify`, a bucket the destination doesn't have |
| Error | `Bucket differs` | With `--verify`, the bucket's count of each kind of difference |
| Error | `Stopped` | The `signal` that stopped the run |
| Error | `Unexpected error` | The `error`, with its traceback |

`result` is `success`, `failed` or `stopped`, and matches the [exit code](/s3mirror/reference/exit-codes/):
0, 1, and 130 or 143. A mirror's `Run finished` has the totals `copied`, `deleted` and `size`, and
`unverified` when some copies weren't verified. A check's has the `objects` it compared and the
counts `missing_buckets`, `missing`, `extra`, `size_differs`, `etag_differs` and
`metadata_differs`, leaving out a count whose comparison wasn't made.

## A bucket at debug level

Debug adds the settings in use, with access key IDs shortened to their first and last four
characters (or `***` if they're shorter than 20), every listing, every copy and deletion decision,
every key copied or deleted, and progress every 50 copies. This is one bucket at debug level: one
object changed size, one changed its content at the same size, one is new, and one exists only at
the destination.

```text title="Output"
2026-12-21T20:06:55Z DEBUG copy       To copy | bucket=app-data key=config/settings.json reason=size source_bytes=2382 destination_bytes=2152
2026-12-21T20:06:55Z DEBUG copy       To copy | bucket=app-data key=exports/2026-11-02.csv reason=etag source=e66daf0b96671e95baf84b8a0f32714d destination=4497267c46814fe5220acc0e61391ff8
2026-12-21T20:06:55Z DEBUG copy       To copy | bucket=app-data key=exports/2026-11-03.csv reason=new size=48.7KiB
2026-12-21T20:06:55Z DEBUG bucket     Listed | bucket=app-data side=source objects=4 pages=1 size=148.8KiB
2026-12-21T20:06:55Z DEBUG delete     To delete | bucket=app-data key=exports/old-report.csv
2026-12-21T20:06:55Z DEBUG bucket     Listed | bucket=app-data side=destination objects=4 pages=1 size=101.0KiB
2026-12-21T20:06:55Z DEBUG copy       Copied | bucket=app-data key=config/settings.json size=2.3KiB
2026-12-21T20:06:55Z DEBUG copy       Copied | bucket=app-data key=exports/2026-11-03.csv size=48.7KiB
2026-12-21T20:06:55Z DEBUG copy       Copied | bucket=app-data key=exports/2026-11-02.csv size=49.8KiB
2026-12-21T20:06:55Z DEBUG bucket     Bucket compared | bucket=app-data objects=4 destination_objects=4 copies=3 deletes=1 size=100.8KiB
2026-12-21T20:06:55Z DEBUG delete     Deleted | bucket=app-data key=exports/old-report.csv
2026-12-21T20:06:55Z INFO  bucket     Bucket finished | result=success bucket=app-data objects=4 copied=3 deleted=1 size=100.8KiB duration=0s
```

The decisions come as s3mirror walks both listings together, and each copy starts as soon as it's
found, so `Listed` comes when a side's last page has been read, and `Bucket compared` once both
listings and every copy have finished, just before the deletes. A size difference gives both sizes
in bytes, since two sizes a few bytes apart look the same in KiB.

## JSON

`--log-format json`, or `S3MIRROR_LOG_FORMAT=json` in the environment, writes the same lines as one
JSON object each, for a log collector. The keys are always `time`, `level`, `component` and `msg`
first, then the fields, with numbers kept as numbers, and a traceback is in a `traceback` key.

```text title="Output"
{"time":"2026-12-21T20:06:55Z","level":"INFO","component":"sync","msg":"Run started","version":"1.4.1","build":"1.4.1","source":"http://127.0.0.1:9000","destination":"http://127.0.0.1:9001","buckets":"all on the source","workers":20,"delete_limit":"deletes off","compare":"etag","verify":"checksums"}
{"time":"2026-12-21T20:06:55Z","level":"INFO","component":"bucket","msg":"Bucket finished","result":"success","bucket":"app-data","objects":4,"copied":3,"deleted":0,"size":"100.8KiB","duration":"0s"}
```

An `S3MIRROR_LOG_FORMAT` that s3mirror doesn't know is warned about once, and the run logs in the
console format.

## The journal

When s3mirror's output goes straight to systemd's journal, as it does from a systemd service or
under `systemd-cat`, each line starts with its priority instead of the time, which the journal
keeps itself. The journal stores that as the line's priority, so you can pick out the warnings and
errors:

```bash
journalctl -u s3mirror.service -p warning
```

s3mirror finds the journal through `JOURNAL_STREAM`, which systemd sets for a service, and
`systemd-cat` for the command it runs from systemd 254 on. In a container nothing sets it, so
`docker logs` shows the console format, time included.

## The log file

With `--log-file`, every line, debug included, is appended to the file in the same format as the
console, or as JSON with `--log-format json`. s3mirror never truncates or rotates the file. It's
opened when the run starts and closed when it ends, so any log rotation tool can rotate it between
runs.

## The classic output

Before 1.4.0, s3mirror printed a banner, a section for each bucket and a summary at the end, and
`--log-format classic` kept that layout until 1.4.3 dropped it. A run that still asks for it, with
the flag or `S3MIRROR_LOG_FORMAT=classic`, logs one warning and carries on in the console format:

```text title="Output"
2026-12-24T14:20:03Z WARN  sync       Log format retired, logging as console | log_format=classic
```
