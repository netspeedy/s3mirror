#!/usr/bin/env python3
"""
S3 Bucket Mirror Script
Professional-grade bucket mirroring for S3-compatible storage systems.

Features:
- Command-line arguments for flexible configuration
- Config file support (YAML/JSON)
- Multiple output modes (silent/normal/debug)
- File logging with rotation
- Cron-friendly operation
- Detailed statistics and reporting
"""

import argparse
import base64
import dataclasses
import difflib
import hashlib
import io
import json
import logging
import os
import re
import signal
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional, Set, Tuple

import boto3
import botocore
import urllib3
import yaml
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

__version__ = "1.4.2"

log = logging.getLogger("s3mirror")
# Each part of a run logs under its own component.
bucket_log = log.getChild("bucket")
copy_log = log.getChild("copy")
delete_log = log.getChild("delete")
verify_log = log.getChild("verify")
# The output from before the shared log format, which --log-format classic keeps.
classic = log.getChild("classic")

S3_LIBRARIES = frozenset({"botocore", "boto3", "urllib3", "s3transfer"})
LOG_LEVELS = {"WARNING": "WARN", "CRITICAL": "ERROR"}
LOG_FORMATS = ("console", "json")
# sd-daemon(3)'s prefixes, which tell the journal each line's priority.
PRIORITIES = {"DEBUG": 7, "INFO": 6, "WARN": 4, "ERROR": 3}


class LogFormat(logging.Formatter):
    """A record as console lines, with the time, level and component on every line, its
    traceback and an event's body included, or as one JSON object. On systemd's journal,
    which keeps its own time, each line starts with the record's priority in place of the
    time."""

    component = "sync"

    def __init__(self, json_lines: bool = False, journal: bool = False):
        super().__init__()
        self.json_lines, self.journal = json_lines, journal

    def format(self, record: logging.LogRecord) -> str:
        level = LOG_LEVELS.get(record.levelname, record.levelname)
        if record.name.startswith(f"{log.name}."):
            component = record.name.rpartition(".")[2]
        elif record.name.partition(".")[0] in S3_LIBRARIES:
            component = "s3"
        else:
            component = self.component
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created))
        if self.json_lines:
            lines, prefix = [self.json_line(record, when, level, component)], ""
        else:
            text = (
                render(record.msg)
                if isinstance(record.msg, Event)
                else record.getMessage()
            )
            if record.exc_info:
                text += "\n" + self.formatException(record.exc_info)
            if record.stack_info:
                text += "\n" + self.formatStack(record.stack_info)
            lines = text.splitlines() or [""]
            prefix = (
                f"{level:<5} {component:<10} "
                if self.journal
                else f"{when} {level:<5} {component:<10} "
            )
        if self.journal:
            prefix = f"<{PRIORITIES.get(level, 6)}>{prefix}"
        return "\n".join(f"{prefix}{line}".rstrip() for line in lines)

    def json_line(
        self, record: logging.LogRecord, when: str, level: str, component: str
    ) -> str:
        """The record as one JSON object, its event's fields after the message."""
        message = record.msg if isinstance(record.msg, Event) else None
        line = {
            "time": when,
            "level": level,
            "component": component,
            "msg": message.what if message else record.getMessage(),
        }
        if message:
            line |= {
                key: json_value(value)
                for key, value in message.fields.items()
                if value is not None
            }
            line |= {"body": message.body} if message.body else {}
        if record.exc_info:
            line["traceback"] = self.formatException(record.exc_info)
        if record.stack_info:
            line["stack"] = self.formatStack(record.stack_info)
        return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


def json_value(value):
    """A field as JSON keeps it: numbers and booleans as they are, anything else as text."""
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def on_journal(stream) -> bool:
    """Whether the stream is systemd's journal: JOURNAL_STREAM names its device and inode."""
    if not (expected := os.environ.get("JOURNAL_STREAM")):
        return False
    try:
        info = os.fstat(stream.fileno())
    except (OSError, ValueError):
        return False
    return expected == f"{info.st_dev}:{info.st_ino}"


@dataclasses.dataclass(frozen=True)
class Event:
    """What a log line says, as data: what happened, its fields and any lines that
    follow. render() decides how it reads, for the console and for any other handler."""

    what: str
    fields: dict = dataclasses.field(default_factory=dict)
    body: str = ""
    block: bool = False

    def __str__(self) -> str:
        return render(self)


def event(what: str, body: str = "", **fields) -> Event:
    """A log line's event and its fields. A field that's None is left out."""
    return Event(what, fields, body)


def startup(headline: str, **settings) -> Event:
    """A long-running command's first lines: what started, then its settings."""
    return Event(headline, settings, block=True)


FIELD_QUOTED = re.compile(r'[\s"=]')
BREAKS = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")


def render(line: Event) -> str:
    """An event as one line, its fields as logfmt after a pipe, or a start-up block with
    its settings below it as labels and values in one column; then the lines that follow
    it, indented."""
    fields = {key: value for key, value in line.fields.items() if value is not None}
    if line.block:
        labels = {key: f"{key.replace('_', ' ').capitalize()}:" for key in fields}
        width = max(map(len, labels.values()), default=0) + 1
        lines = [
            line.what,
            *(f"  {labels[key]:<{width}}{value}" for key, value in fields.items()),
        ]
    else:
        pairs = " ".join(f"{key}={field_value(value)}" for key, value in fields.items())
        lines = [f"{line.what} | {pairs}" if pairs else line.what]
    return "\n".join([*lines, *(f"  {text}" for text in line.body.splitlines())])


def field_value(value) -> str:
    """A field's value as logfmt gives it, quoted when it holds a space, quote or =."""
    text = (
        str(value).lower()
        if isinstance(value, bool)
        else BREAKS.sub(" ", str(value)).strip()
    )
    if text and not FIELD_QUOTED.search(text):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def log_time(when: datetime) -> str:
    """A time as a log line gives it, in UTC to the second."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_span(seconds: float) -> str:
    """A duration as a log line gives it: 42s, 5m29s, 4h or 3h12m."""
    hours, rest = divmod(max(int(seconds), 0), 3600)
    minutes, whole = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    if minutes:
        return f"{minutes}m{whole}s" if whole else f"{minutes}m"
    return f"{whole}s"


def log_until(seconds: float) -> str:
    """How long until something, to the minute, so an hourly line says 10h rather than
    9h59m."""
    return log_span(round(seconds / 60) * 60)


def log_size(count: int) -> str:
    """A size in bytes as a log line gives it: 512B, 8.0MiB or 25.9GiB."""
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TiB"


def log_finished(what: str, started: float, fields: dict) -> None:
    """How a run ended. It's INFO whatever the result: a failure has said why at ERROR."""
    log.info(event(what, **fields, duration=log_span(time.monotonic() - started)))


def unexpected(
    logger: logging.Logger, exc: BaseException, what: str = "", **fields
) -> None:
    """Logs an error nothing expected, with its traceback, once however many pieces of
    work it ends, so it comes before each one's finished line."""
    if getattr(exc, "logged", False):
        return
    said = f"{what} failed unexpectedly" if what else "Unexpected error"
    logger.error(
        event(said, **fields, error=repr(exc)),
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    with suppress(AttributeError):
        exc.logged = True


# ==========================================
# DEFAULT CONFIGURATION
# ==========================================

DEFAULT_CONFIG = {
    "source": {
        "endpoint_url": "https://s3.source.example.com",
        "aws_access_key_id": "SOURCE_ACCESS_KEY",
        "aws_secret_access_key": "SOURCE_SECRET_KEY",
        "region_name": "us-east-1",
        "verify_ssl": True,
    },
    "destination": {
        "endpoint_url": "https://s3.destination.example.com",
        "aws_access_key_id": "DEST_ACCESS_KEY",
        "aws_secret_access_key": "DEST_SECRET_KEY",
        "region_name": "us-east-1",
        "verify_ssl": True,
    },
    "performance": {
        "max_workers": 20,
        "multipart_threshold": 8_388_608,  # 8MB
        "multipart_chunksize": 8_388_608,  # 8MB
        "max_concurrency": 10,
        "max_pool_connections": 50,
    },
    "sync": {
        "delete_extraneous": True,
        "max_delete_percent": None,
        "max_delete_percent_by_bucket": {},
        "include_buckets": [],
        "exclude_buckets": [],
        "compare": "etag",
        "verify_checksums": True,
    },
}

COMPARE_MODES = ("etag", "size")

# Environment variables that override the config file's endpoints and keys, so the
# keys can come from a secret store instead of a file on disk.
ENVIRONMENT = {
    f"S3MIRROR_{side.upper()}_{name}": (side, key)
    for side in ("source", "destination")
    for name, key in (
        ("ENDPOINT_URL", "endpoint_url"),
        ("ACCESS_KEY_ID", "aws_access_key_id"),
        ("SECRET_ACCESS_KEY", "aws_secret_access_key"),
    )
}


# The built-in placeholder key IDs aren't credentials, and seeing one in the output
# is how a config that never set its keys gets noticed.
PLACEHOLDER_KEY_IDS = {
    DEFAULT_CONFIG[side]["aws_access_key_id"] for side in ("source", "destination")
}


def redact_key_id(value):
    """An access key ID shortened for output to its first and last four characters.

    That's enough to tell which key is in use without printing the key. On AWS the
    first four only say what kind of key it is (AKIA long-term, ASIA temporary), the
    last four are what `aws configure list` shows, and the twelve in between stay
    hidden, so the ID can't be used to look up the AWS account it belongs to. A key
    ID shorter than 20 characters is hidden entirely, since four and four would be
    most of it. null, which hands the side to boto3's credential chain, and the
    placeholders are left as they are.
    """
    if value is None or value in PLACEHOLDER_KEY_IDS:
        return value
    value = str(value)
    if len(value) < 20:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


# S3's upload limits. s3transfer can only keep an upload within them when it knows
# the object's size, and s3mirror streams each object without one, so
# part_size_for() picks the part size per object instead.
MIB = 1024**2
MAX_PARTS = 10_000
MIN_PART_SIZE = 5 * MIB
MAX_PART_SIZE = 5 * 1024**3
MAX_PUT_SIZE = 5 * 1024**3
BUFFERED_PUT_SIZE = 8 * MIB

COPY_ATTEMPTS = 3
RETRY_DELAY = 1.0

# What copy_object() returns for a copy that worked.
VERIFIED = "verified"
UNVERIFIED = "unverified"
UNCHECKED = "unchecked"

# The object metadata s3mirror copies, as boto3 names it, with the HTTP header each
# one is sent as. User metadata, the x-amz-meta-* headers, is copied as well.
METADATA_HEADERS = {
    "CacheControl": "Cache-Control",
    "ContentDisposition": "Content-Disposition",
    "ContentEncoding": "Content-Encoding",
    "ContentLanguage": "Content-Language",
    "ContentType": "Content-Type",
    "Expires": "Expires",
    "WebsiteRedirectLocation": "x-amz-website-redirect-location",
}

ETAG_PATTERN = re.compile(r"([0-9a-f]{32})(?:-([1-9][0-9]*))?")


def part_size_for(object_size: int, configured: int) -> int:
    """The part size to upload an object with: `configured`, or larger if need be.

    It's raised, in whole MiB, just far enough that the object fits in MAX_PARTS
    parts, and kept between S3's 5 MiB minimum and 5 GiB maximum part size.
    """
    part_size = max(configured, MIN_PART_SIZE)
    needed = -(-object_size // MAX_PARTS)
    if needed > part_size:
        part_size = -(-needed // MIB) * MIB
    return min(part_size, MAX_PART_SIZE)


def normalise_etag(etag: Optional[str]) -> str:
    """An ETag without its quotes, in lower case, so two of them can be compared."""
    return (etag or "").strip().strip('"').lower()


def parse_etag(etag: str) -> Tuple[Optional[str], Optional[int]]:
    """Split an MD5-style ETag into its hex digest and its part count.

    A plain ETag, the MD5 of the content, has no part count. A multipart one ends in
    -N. Anything else, such as an encrypted object's ETag on AWS, gives (None, None).
    """
    match = ETAG_PATTERN.fullmatch(normalise_etag(etag))
    if not match:
        return None, None
    return match.group(1), int(match.group(2)) if match.group(2) else None


def source_part_size(size: int, parts: int) -> Optional[int]:
    """The part size a multipart object was most likely uploaded with, or None.

    Every part but the last has the same size P, so (parts - 1) * P < size <=
    parts * P, and S3 needs P to be at least 5 MiB unless there's one part. A
    power-of-two number of MiB in that range wins, since at most one fits when there
    are two or more parts; otherwise the smallest whole number of MiB that fits.
    """
    if parts == 1:
        return size if size <= MAX_PART_SIZE else None
    low = max(-(-size // parts), MIN_PART_SIZE)
    high = min(-(-size // (parts - 1)) - 1, MAX_PART_SIZE)
    whole_mib = range(-(-low // MIB), high // MIB + 1)
    for mib in whole_mib:
        if mib & (mib - 1) == 0:
            return mib * MIB
    return whole_mib[0] * MIB if whole_mib else None


def multipart_etag(part_digests: List[bytes]) -> str:
    """The ETag S3 gives a multipart upload of parts with these MD5 digests."""
    return f"{hashlib.md5(b''.join(part_digests)).hexdigest()}-{len(part_digests)}"


def content_md5(hex_digest: str) -> str:
    """An MD5 hex digest as the base64 value the Content-MD5 header takes."""
    return base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")


def metadata_of(response: dict) -> dict:
    """The metadata s3mirror copies, from a HeadObject response, as upload arguments."""
    found = {name: response[name] for name in METADATA_HEADERS if response.get(name)}
    if response.get("Metadata"):
        found["Metadata"] = response["Metadata"]
    return found


def metadata_differences(source: dict, destination: dict) -> List[str]:
    """The headers whose values differ between two metadata_of() results."""
    differ = [
        header
        for name, header in METADATA_HEADERS.items()
        if source.get(name) != destination.get(name)
    ]
    src_user = source.get("Metadata", {})
    dest_user = destination.get("Metadata", {})
    differ += [
        f"x-amz-meta-{name}"
        for name in sorted(set(src_user) | set(dest_user))
        if src_user.get(name) != dest_user.get(name)
    ]
    return differ


def part_lengths(size: int, part_size: int) -> List[int]:
    """The length of each part when `size` bytes are split into `part_size` parts."""
    if size == 0:
        return [0]
    full, rest = divmod(size, part_size)
    return [part_size] * full + ([rest] if rest else [])


class CopyCheckFailed(Exception):
    """A copy that didn't read or write what it should have."""


class ChecksumMismatch(CopyCheckFailed):
    """A copy whose MD5 or ETag didn't come out as the source's."""


def digest_error(err: Exception) -> bool:
    """Whether a failed copy was refused over its MD5, by s3mirror or the store."""
    if isinstance(err, ChecksumMismatch):
        return True
    if isinstance(err, botocore.exceptions.ClientError):
        return err.response.get("Error", {}).get("Code") in {
            "BadDigest",
            "InvalidDigest",
        }
    return False


class HashingReader:  # pylint: disable=too-few-public-methods
    """Wraps a source body for a streamed upload, hashing and counting what's read.

    With a length, it hands over only that many bytes, one part of a multipart copy,
    and fails if the source ends first; with whole, it hashes them into that too. It
    has no seek(), so botocore never tries to rewind it: a retry reopens the source
    instead. It only calls read(), since older botocores, such as Debian 13's 1.37,
    have no readinto().
    """

    def __init__(self, stream, length=None, whole=None):
        self._stream = stream
        self._limit = length
        self.whole = whole
        self.md5 = hashlib.md5()
        self.length = 0

    def read(self, amt=None):
        """Read up to amt bytes, or the rest with no amt."""
        amt = amt if amt is not None and amt >= 0 else None
        if self._limit is not None:
            left = self._limit - self.length
            amt = left if amt is None else min(amt, left)
            if amt == 0:
                return b""
        data = self._stream.read(amt)
        if self._limit is not None and not data:
            raise CopyCheckFailed(f"the source ended {left} bytes early")
        self.md5.update(data)
        if self.whole is not None:
            self.whole.update(data)
        self.length += len(data)
        return data

    def check(self, size: int, md5: str) -> None:
        """Fail unless size bytes were read and their MD5 is the source's ETag."""
        if self.length != size or self.md5.hexdigest() != md5:
            raise ChecksumMismatch(
                f"read {self.length} bytes with MD5 {self.md5.hexdigest()} from the "
                f"source, whose ETag is {md5}"
            )


def check_stored(response: dict, expected: str, what: str) -> str:
    """Return the ETag the destination stored, failing unless it's the expected one."""
    stored = normalise_etag(response.get("ETag"))
    if stored != expected:
        raise ChecksumMismatch(f"the destination's ETag is {stored}, not {what}")
    return stored


class StopRequested(BaseException):
    """Raised in the main thread by SIGINT or SIGTERM, to stop the run.

    It's a BaseException, like KeyboardInterrupt, so the `except Exception` handlers
    that turn a failed call into a logged error don't swallow it.
    """

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _stop_on_signal(signum, _frame):
    # Stop cleanly on the first signal. A second one, while the transfers already
    # running are finishing, stops at once.
    signal.signal(signal.SIGINT, _stop_now)
    signal.signal(signal.SIGTERM, _stop_now)
    raise StopRequested(signum)


def _stop_now(signum, _frame):
    classic.warning("Stopping now, without waiting for the transfers in progress")
    log.warning(event("Stopping now", signal=signal.Signals(signum).name))
    logging.shutdown()
    os._exit(128 + signum)  # pylint: disable=protected-access


class ColoredFormatter(logging.Formatter):
    """Custom formatter with colors for console output."""

    COLORS = {
        "DEBUG": "\033[36m",  # Cyan
        "INFO": "\033[32m",  # Green
        "WARNING": "\033[33m",  # Yellow
        "ERROR": "\033[31m",  # Red
        "CRITICAL": "\033[35m",  # Magenta
        "RESET": "\033[0m",
    }

    def format(self, record):
        original_levelname = record.levelname
        if hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
            levelname = record.levelname
            if levelname in self.COLORS:
                record.levelname = (
                    f"{self.COLORS[levelname]}{levelname}{self.COLORS['RESET']}"
                )
        try:
            return super().format(record)
        finally:
            record.levelname = original_levelname


def status_code(err: Exception) -> Optional[int]:
    """The HTTP status an S3 error came with, or None when nothing answered."""
    if isinstance(err, botocore.exceptions.ClientError):
        return err.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return None


def connection_failed(side: str, err: Exception) -> Event:
    """The connection check's failure on one side."""
    return event(
        "Connection failed", side=side, status_code=status_code(err), error=err
    )


def bucket_check_failed(bucket: str, side: str, err: Exception) -> Event:
    """A HeadBucket that answered neither yes nor a clean no."""
    return event(
        "Bucket check failed",
        bucket=bucket,
        side=side,
        status_code=status_code(err),
        error=err,
    )


def object_differs(bucket: str, key: str, kind: str, seen: dict) -> Event:
    """One object that differs between the two sides. Sizes are exact, in bytes, since
    two sizes a few bytes apart look the same in GiB."""
    fields = dict(seen)
    if kind == "size":
        fields = {
            "source_bytes": seen["source"],
            "destination_bytes": seen["destination"],
        }
    elif kind == "metadata":
        fields = {"headers": ",".join(seen["headers"])}
    return event("Object differs", bucket=bucket, key=key, difference=kind, **fields)


def bucket_create_failed(bucket: str, err: Exception) -> Event:
    """A CreateBucket on the destination that failed."""
    return event(
        "Bucket create failed", bucket=bucket, status_code=status_code(err), error=err
    )


class S3Mirror:  # pylint: disable=too-many-instance-attributes
    """High-performance S3 bucket mirroring engine."""

    def __init__(self, config: dict):
        self.config = config

        perf = config["performance"]
        self.max_workers = perf["max_workers"]
        self.multipart_threshold = perf["multipart_threshold"]
        self.multipart_chunksize = perf["multipart_chunksize"]
        self.max_concurrency = perf["max_concurrency"]
        self.max_pool_connections = perf["max_pool_connections"]

        sync = config["sync"]
        self.delete_extraneous = sync["delete_extraneous"]
        self.max_delete_percent = sync["max_delete_percent"]
        self.max_delete_percent_by_bucket = dict(sync["max_delete_percent_by_bucket"])
        self.include_buckets = list(dict.fromkeys(sync["include_buckets"]))
        self.exclude_buckets = set(sync["exclude_buckets"])
        self.compare = sync["compare"]
        self.verify_checksums = sync["verify_checksums"]

        classic.debug("=" * 70)
        classic.debug("INITIALIZATION")
        classic.debug("=" * 70)
        classic.debug("Source endpoint: %s", config["source"]["endpoint_url"])
        classic.debug("Source region: %s", config["source"]["region_name"])
        classic.debug(
            "Source access key: %s",
            redact_key_id(config["source"]["aws_access_key_id"]),
        )
        classic.debug(
            "Destination endpoint: %s",
            config["destination"]["endpoint_url"],
        )
        classic.debug("Destination region: %s", config["destination"]["region_name"])
        classic.debug(
            "Destination access key: %s",
            redact_key_id(config["destination"]["aws_access_key_id"]),
        )
        classic.debug("Max workers: %d", self.max_workers)
        classic.debug(
            "Multipart threshold: %s", self._format_bytes(self.multipart_threshold)
        )
        classic.debug(
            "Multipart chunk size: %s", self._format_bytes(self.multipart_chunksize)
        )
        classic.debug("Max concurrency: %d", self.max_concurrency)
        classic.debug("Connection pool: %d", self.max_pool_connections)
        classic.debug("Delete extraneous: %s", self.delete_extraneous)
        classic.debug("Compare: %s", self.compare)
        classic.debug("Verify checksums: %s", self.verify_checksums)
        classic.debug("")
        log.debug(
            event(
                "Settings",
                source_region=config["source"]["region_name"],
                source_key=redact_key_id(config["source"]["aws_access_key_id"]),
                destination_region=config["destination"]["region_name"],
                destination_key=redact_key_id(
                    config["destination"]["aws_access_key_id"]
                ),
                multipart_threshold=log_size(self.multipart_threshold),
                multipart_chunksize=log_size(self.multipart_chunksize),
                max_concurrency=self.max_concurrency,
                max_pool_connections=self.max_pool_connections,
            )
        )

        self.source_client = self._create_client(config["source"], "SOURCE")
        self.dest_client = self._create_client(config["destination"], "DESTINATION")

        self._stats_lock = Lock()
        self.stats = {
            "buckets_processed": 0,
            "buckets_created": 0,
            "buckets_skipped": 0,
            "objects_copied": 0,
            "objects_unverified": 0,
            "objects_deleted": 0,
            "objects_checked": 0,
            "bytes_transferred": 0,
            "errors": 0,
            "start_time": time.time(),
        }
        self.differences = {
            "missing_buckets": 0,
            "missing": 0,
            "extra": 0,
            "size": 0,
            "etag": 0,
            "metadata": 0,
        }
        self.buckets_selected = 0
        self.buckets_failed = 0

    @property
    def named_buckets(self) -> List[str]:
        """The buckets named with --bucket or include_buckets, minus exclusions."""
        return [b for b in self.include_buckets if b not in self.exclude_buckets]

    def _transfer_config(self, part_size: int) -> TransferConfig:
        return TransferConfig(
            multipart_threshold=self.multipart_threshold,
            multipart_chunksize=part_size,
            max_concurrency=self.max_concurrency,
            use_threads=True,
            max_io_queue=1000,
        )

    @contextmanager
    def _workers(self):
        """A thread pool that drops the work still queued when the run is stopped.

        On Ctrl+C or SIGTERM the transfers already running are left to finish, so
        none is cut off halfway, and the rest are cancelled.
        """
        executor = ThreadPoolExecutor(max_workers=self.max_workers)
        try:
            yield executor
        except BaseException as err:
            if isinstance(err, (StopRequested, KeyboardInterrupt)):
                classic.warning(
                    "  Stopping: dropping the queued work and waiting for the "
                    "transfers already running"
                )
                signum = getattr(err, "signum", signal.SIGINT)
                log.warning(event("Stopping", signal=signal.Signals(signum).name))
            executor.shutdown(wait=True, cancel_futures=True)
            raise
        executor.shutdown(wait=True)

    def _each_result(self, executor, function, items):
        """Call function on each item in the pool, yielding the results as they come.

        Only a few calls per worker wait in the queue at once. Queueing a call costs a
        few KB, so queueing a whole bucket of hundreds of thousands of objects up front
        took gigabytes.
        """
        pending = set()
        for item in items:
            pending.add(executor.submit(function, item))
            if len(pending) >= self.max_workers * 4:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    yield future.result()
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                yield future.result()

    def _create_client(self, endpoint_config: dict, label: str):
        s3_options = {"addressing_style": "path"}
        if self.verify_checksums and label == "DESTINATION":
            # Signing a body means hashing it before it's sent, which needs a body it
            # can rewind, and a streamed copy can't be. Content-MD5 and the ETag
            # checks cover the body instead.
            s3_options["payload_signing_enabled"] = False
        boto_config = Config(
            signature_version="s3v4",
            s3=s3_options,
            max_pool_connections=self.max_pool_connections,
            retries={"max_attempts": 3, "mode": "adaptive"},
            tcp_keepalive=True,
            # Content-MD5 does the integrity checking. botocore's own CRC checksums
            # go in aws-chunked trailers, which not every S3-compatible store takes.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )

        classic.debug("Creating %s client...", label)

        return boto3.client(
            "s3",
            endpoint_url=endpoint_config["endpoint_url"],
            aws_access_key_id=endpoint_config["aws_access_key_id"],
            aws_secret_access_key=endpoint_config["aws_secret_access_key"],
            region_name=endpoint_config["region_name"],
            verify=endpoint_config.get("verify_ssl", True),
            config=boto_config,
        )

    def verify_connections(self) -> bool:
        """Test connectivity to both endpoints."""
        classic.debug("=" * 70)
        classic.debug("CONNECTION VERIFICATION")
        classic.debug("=" * 70)

        if self.include_buckets:
            return self._check_named_buckets()

        # Test source
        classic.debug("Testing SOURCE: %s", self.config["source"]["endpoint_url"])
        try:
            response = self.source_client.list_buckets()
            bucket_count = len(response["Buckets"])
            classic.info("✓ Source connected successfully (%d buckets)", bucket_count)
            log.info(event("Source connected", buckets=bucket_count))
            classic.debug(
                "  Response metadata: %s",
                response["ResponseMetadata"]["HTTPStatusCode"],
            )
            if bucket_count > 0:
                bucket_names = [b["Name"] for b in response["Buckets"][:5]]
                classic.debug("  Sample buckets: %s", ", ".join(bucket_names))
                if bucket_count > 5:
                    classic.debug("  ... and %d more", bucket_count - 5)
        except botocore.exceptions.ClientError as err:
            classic.error("✗ Source connection FAILED")
            classic.error("  Error code: %s", err.response["Error"]["Code"])
            classic.error("  Error message: %s", err.response["Error"]["Message"])
            classic.error(
                "  HTTP status: %s",
                err.response["ResponseMetadata"]["HTTPStatusCode"],
            )
            log.error(connection_failed("source", err))
            return False
        except Exception as err:  # pylint: disable=broad-except
            classic.error("✗ Source connection error: %s", err)
            log.error(connection_failed("source", err))
            return False

        # Test destination
        classic.debug(
            "Testing DESTINATION: %s", self.config["destination"]["endpoint_url"]
        )
        try:
            response = self.dest_client.list_buckets()
            bucket_count = len(response["Buckets"])
            classic.info(
                "✓ Destination connected successfully (%d buckets)", bucket_count
            )
            log.info(event("Destination connected", buckets=bucket_count))
            classic.debug(
                "  Response metadata: %s",
                response["ResponseMetadata"]["HTTPStatusCode"],
            )
        except botocore.exceptions.ClientError as err:
            classic.error("✗ Destination connection FAILED")
            classic.error("  Error code: %s", err.response["Error"]["Code"])
            classic.error("  Error message: %s", err.response["Error"]["Message"])
            classic.error(
                "  HTTP status: %s",
                err.response["ResponseMetadata"]["HTTPStatusCode"],
            )
            log.error(connection_failed("destination", err))
            return False
        except Exception as err:  # pylint: disable=broad-except
            classic.error("✗ Destination connection error: %s", err)
            log.error(connection_failed("destination", err))
            return False

        classic.debug("")
        return True

    def _check_named_buckets(self) -> bool:
        """The connection check when buckets are named: HeadBucket, never ListBuckets.

        A key scoped to the named buckets usually can't list the others. Each named
        bucket must be on the source, and on the destination it must either be there
        or answer a clean 404, so it can be created.
        """
        source_ok = True
        for bucket in self.named_buckets:
            exists, err = self._bucket_state(self.source_client, bucket)
            if exists is False:
                classic.error("✗ Source bucket not found: %s", bucket)
                log.error(event("Bucket not found", side="source", bucket=bucket))
            elif exists is None:
                classic.error("✗ Source bucket %s can't be checked: %s", bucket, err)
                log.error(bucket_check_failed(bucket, "source", err))
            source_ok = source_ok and bool(exists)
        if source_ok:
            classic.info(
                "✓ Source connected successfully (%d named buckets found)",
                len(self.named_buckets),
            )
            log.info(event("Source connected", named=len(self.named_buckets)))

        dest_ok = True
        present = 0
        for bucket in self.named_buckets:
            exists, err = self._bucket_state(self.dest_client, bucket)
            if exists is None:
                classic.error(
                    "✗ Destination bucket %s can't be checked: %s", bucket, err
                )
                log.error(bucket_check_failed(bucket, "destination", err))
                dest_ok = False
            present += bool(exists)
        if dest_ok:
            classic.info(
                "✓ Destination connected successfully (%d of %d named buckets there)",
                present,
                len(self.named_buckets),
            )
            log.info(
                event(
                    "Destination connected",
                    named=len(self.named_buckets),
                    present=present,
                )
            )
        classic.debug("")
        return source_ok and dest_ok

    @staticmethod
    def _bucket_state(
        client, bucket: str
    ) -> Tuple[Optional[bool], Optional[Exception]]:
        """HeadBucket: (True, None) if the bucket's there, (False, err) for a 404.

        Anything else, such as a 403 for a bucket the key can't see, is (None, err),
        because acting on it would be a guess.
        """
        try:
            client.head_bucket(Bucket=bucket)
            return True, None
        except botocore.exceptions.ClientError as err:
            error = err.response.get("Error", {})
            status = err.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 or error.get("Code") in {"404", "NoSuchBucket"}:
                return False, err
            return None, err
        except botocore.exceptions.BotoCoreError as err:
            return None, err

    def get_source_buckets(self) -> Optional[List[str]]:
        """Return the source's bucket names, or None if they couldn't be listed.

        Named buckets are returned as they are, already checked by the connection
        check, without listing the source's buckets.
        """
        if self.include_buckets:
            all_buckets = self.include_buckets
        else:
            try:
                response = self.source_client.list_buckets()
            except (
                botocore.exceptions.BotoCoreError,
                botocore.exceptions.ClientError,
            ) as err:
                classic.error("Failed to list source buckets: %s", err)
                log.error(event("Listing buckets failed", side="source", error=err))
                self.stats["errors"] += 1
                return None
            all_buckets = [b["Name"] for b in response["Buckets"]]

        buckets = [b for b in all_buckets if b not in self.exclude_buckets]

        if self.exclude_buckets:
            excluded = [b for b in all_buckets if b in self.exclude_buckets]
            if excluded:
                classic.info(
                    "Excluding %d bucket(s): %s", len(excluded), ", ".join(excluded)
                )
                classic.debug("  Excluded buckets: %s", excluded)
                log.info(
                    event(
                        "Buckets excluded",
                        count=len(excluded),
                        names=",".join(excluded),
                    )
                )

        classic.debug("Total buckets to sync: %d", len(buckets))
        self.buckets_selected = len(buckets)
        return buckets

    def bucket_exists(self, bucket_name: str) -> Optional[bool]:
        """Check whether the bucket exists on the destination.

        Only a 404 means it doesn't. Anything else, such as a 403 for a bucket the
        credential can't see, returns None, because creating a bucket on the strength
        of it would be a guess.
        """
        exists, err = self._bucket_state(self.dest_client, bucket_name)
        if exists is None:
            classic.error("  ✗ Failed to check bucket on destination: %s", err)
            bucket_log.error(bucket_check_failed(bucket_name, "destination", err))
        return exists

    def create_bucket(self, bucket_name: str) -> bool:
        """Create bucket on destination, in the destination client's region."""
        params = {"Bucket": bucket_name}
        # AWS creates a bucket in us-east-1 when there's no location constraint, and
        # rejects one that names us-east-1. Every other region has to be named, and
        # must match the region the request is signed for.
        region = self.dest_client.meta.region_name
        if region and region not in {"us-east-1", "aws-global"}:
            params["CreateBucketConfiguration"] = {"LocationConstraint": region}
        try:
            classic.debug(
                "  Creating bucket on destination in %s...",
                region or "the default region",
            )
            self.dest_client.create_bucket(**params)
            classic.info("  ✓ Created bucket: %s", bucket_name)
            bucket_log.info(event("Bucket created", bucket=bucket_name, region=region))
            self.stats["buckets_created"] += 1
            return True
        except botocore.exceptions.ClientError as err:
            classic.error("  ✗ Failed to create bucket: %s", err)
            classic.debug("    Error details: %s", err.response)
            bucket_log.error(bucket_create_failed(bucket_name, err))
            self.stats["errors"] += 1
            return False
        except botocore.exceptions.BotoCoreError as err:
            classic.error("  ✗ Failed to create bucket: %s", err)
            bucket_log.error(bucket_create_failed(bucket_name, err))
            self.stats["errors"] += 1
            return False

    def list_objects(
        self, client, bucket_name: str, label: str
    ) -> Optional[Dict[str, Tuple[int, str]]]:
        """List every object in a bucket as {key: (size, ETag)}.

        Returns None if the listing didn't complete, which is never the same as an
        empty bucket: a partial listing would make the missing keys look extraneous.
        """
        objects: Dict[str, Tuple[int, str]] = {}
        page_count = 0
        classic.debug("  Listing %s objects...", label)
        try:
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket_name):
                page_count += 1
                for obj in page.get("Contents", []):
                    objects[obj["Key"]] = (obj["Size"], normalise_etag(obj.get("ETag")))
        except (
            botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError,
        ) as err:
            classic.error(
                "  Failed to list objects in %s on the %s: %s", bucket_name, label, err
            )
            classic.debug(
                "    Listed %d objects across %d page(s) before the failure",
                len(objects),
                page_count,
            )
            bucket_log.error(
                event(
                    "Listing failed",
                    bucket=bucket_name,
                    side=label,
                    listed=len(objects),
                    status_code=status_code(err),
                    error=err,
                )
            )
            return None

        classic.debug(
            "    Found %d objects across %d page(s)", len(objects), page_count
        )

        sizes = [size for size, _ in objects.values()]
        if objects:
            total_size = sum(sizes)
            avg_size = total_size / len(sizes)
            classic.debug("    Total size: %s", self._format_bytes(total_size))
            classic.debug("    Average size: %s", self._format_bytes(int(avg_size)))
            classic.debug("    Largest: %s", self._format_bytes(max(sizes)))
            classic.debug("    Smallest: %s", self._format_bytes(min(sizes)))
        bucket_log.debug(
            event(
                "Listed",
                bucket=bucket_name,
                side=label,
                objects=len(objects),
                pages=page_count,
                size=log_size(sum(sizes)),
            )
        )

        return objects

    def copy_object(self, bucket: str, key: str) -> Optional[str]:
        """Copy one object, returning VERIFIED, UNVERIFIED or UNCHECKED, or None.

        A failed attempt reopens the source and starts the object again.
        """
        for attempt in range(1, COPY_ATTEMPTS + 1):
            try:
                outcome, size = self._copy_once(bucket, key)
            except Exception as err:  # pylint: disable=broad-except
                if attempt == COPY_ATTEMPTS:
                    classic.error("    ✗ Failed to copy %s: %s", key, err)
                    hint = None
                    if self.verify_checksums and digest_error(err):
                        classic.error(
                            "      If this store's ETags aren't MD5s of the content, "
                            "set sync.verify_checksums to false"
                        )
                        hint = (
                            "set sync.verify_checksums to false if the destination's "
                            "ETags aren't MD5s of the content"
                        )
                    copy_log.error(
                        event(
                            "Copy failed",
                            bucket=bucket,
                            key=key,
                            attempts=COPY_ATTEMPTS,
                            error=err,
                            hint=hint,
                        )
                    )
                    return None
                classic.warning(
                    "    Retrying %s (attempt %d of %d): %s",
                    key,
                    attempt + 1,
                    COPY_ATTEMPTS,
                    err,
                )
                copy_log.warning(
                    event(
                        "Copy retry",
                        bucket=bucket,
                        key=key,
                        attempt=attempt + 1,
                        wait=log_span(RETRY_DELAY * attempt),
                        error=err,
                    )
                )
                time.sleep(RETRY_DELAY * attempt)
                continue

            with self._stats_lock:
                self.stats["bytes_transferred"] += size
            classic.debug("    ✓ %s [%s]", key, self._format_bytes(size))
            copy_log.debug(event("Copied", bucket=bucket, key=key, size=log_size(size)))
            return outcome
        return None

    def _copy_once(self, bucket: str, key: str) -> Tuple[str, int]:
        """One attempt at copying an object, returning how it was checked and its size.

        The size, ETag and metadata come from HeadObject, because some stores, RustFS
        among them, leave x-amz-website-redirect-location out of GetObject. The GET
        asks for that ETag, so an object that changes in between fails the attempt
        rather than being copied with the old version's metadata.
        """
        head = self.source_client.head_object(Bucket=bucket, Key=key)
        size = head["ContentLength"]
        etag = head.get("ETag")
        extra = metadata_of(head)
        if head.get("ExpiresString") and "Expires" not in extra:
            classic.warning(
                "    ⚠ %s: its Expires header, %r, isn't a date, so it isn't copied",
                key,
                head["ExpiresString"],
            )
            copy_log.warning(
                event(
                    "Expires not copied",
                    bucket=bucket,
                    key=key,
                    expires=head["ExpiresString"],
                    reason="not_a_date",
                )
            )
        open_source = partial(self._open_source, bucket, key, etag)
        if self.verify_checksums:
            return self._copy_checked(bucket, key, open_source, size, etag, extra), size
        body = open_source()
        try:
            part_size = part_size_for(size, self.multipart_chunksize)
            self.dest_client.upload_fileobj(
                body,
                bucket,
                key,
                ExtraArgs=extra,
                Config=self._transfer_config(part_size),
            )
        finally:
            body.close()
        return UNCHECKED, size

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _open_source(self, bucket, key, etag, first=None, last=None):
        """The source object's body, or bytes first to last of it, while its ETag holds."""
        ranged = {"Range": f"bytes={first}-{last}"} if first is not None else {}
        condition = {"IfMatch": etag} if etag else {}
        response = self.source_client.get_object(
            Bucket=bucket, Key=key, **condition, **ranged
        )
        return response["Body"]

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _copy_checked(self, bucket, key, open_source, size: int, etag, extra) -> str:
        """Copy so the destination keeps the source's ETag, checking it end to end."""
        source_etag = normalise_etag(etag)
        md5, parts = parse_etag(source_etag)
        if md5 and parts is None:
            if size <= MAX_PUT_SIZE:
                body = open_source()
                try:
                    self._put_checked(bucket, key, body, size, md5, extra)
                finally:
                    body.close()
                return VERIFIED
            self._multipart_checked(
                bucket,
                key,
                open_source,
                part_lengths(size, part_size_for(size, self.multipart_chunksize)),
                extra,
                whole_md5=md5,
            )
            classic.warning(
                "    ⚠ %s is over 5 GiB, too big for one PUT, so its copy has a "
                "multipart ETag; its MD5 matched the source's",
                key,
            )
            copy_log.warning(
                event(
                    "Copy has a multipart ETag",
                    bucket=bucket,
                    key=key,
                    size=log_size(size),
                    reason="over_5gib",
                    md5="matched",
                )
            )
            return VERIFIED

        part_size = source_part_size(size, parts) if parts else None
        if part_size is None:
            part_size = part_size_for(size, self.multipart_chunksize)
        copied = self._multipart_checked(
            bucket, key, open_source, part_lengths(size, part_size), extra
        )
        if copied == source_etag:
            return VERIFIED
        reason = (
            "its part sizes couldn't be worked out"
            if parts
            else "its ETag isn't an MD5"
        )
        classic.warning(
            "    ⚠ %s: copied, but %s, so the copy isn't verified against the "
            "source (source ETag %s, copy %s)",
            key,
            reason,
            source_etag,
            copied,
        )
        copy_log.warning(
            event(
                "Copy not verified",
                bucket=bucket,
                key=key,
                reason="part_sizes_unknown" if parts else "etag_not_md5",
                source_etag=source_etag,
                copy_etag=copied,
            )
        )
        return UNVERIFIED

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _put_checked(self, bucket, key, body, size: int, md5: str, extra) -> None:
        """Copy the body in one PUT whose Content-MD5 is the source's ETag.

        An object up to BUFFERED_PUT_SIZE is read and checked first and sent as bytes,
        which botocore can send again after a dropped connection or a 503.
        """
        reader = HashingReader(body)
        payload = reader.read() if size <= BUFFERED_PUT_SIZE else reader
        if payload is not reader:
            reader.check(size, md5)
        response = self.dest_client.put_object(
            Bucket=bucket,
            Key=key,
            Body=payload,
            ContentLength=size,
            ContentMD5=content_md5(md5),
            **extra,
        )
        reader.check(size, md5)
        check_stored(response, md5, f"the source's {md5}")

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments,too-many-locals
    def _multipart_checked(
        self, bucket, key, open_source, lengths: List[int], extra, whole_md5=None
    ) -> str:
        """Upload the source in parts of these lengths, checking each part's ETag.

        Returns the copy's ETag once it's checked against the one its parts give.
        With whole_md5, the content's MD5 has to match it before the upload is
        completed.
        """
        upload_id = self.dest_client.create_multipart_upload(
            Bucket=bucket, Key=key, **extra
        )["UploadId"]
        send = partial(
            self.dest_client.upload_part, Bucket=bucket, Key=key, UploadId=upload_id
        )
        try:
            whole = hashlib.md5() if whole_md5 else None
            digests: List[bytes] = []
            parts = []
            start = 0
            for number, length in enumerate(lengths, 1):
                fetch = partial(open_source, start, start + length - 1)
                reader, etag = self._upload_part(
                    send, (bucket, key), number, fetch, length, whole
                )
                whole = reader.whole
                start += length
                digests.append(reader.md5.digest())
                parts.append({"PartNumber": number, "ETag": etag})
            if whole_md5 and whole.hexdigest() != whole_md5:
                raise ChecksumMismatch(
                    f"read MD5 {whole.hexdigest()} from the source, whose ETag is "
                    f"{whole_md5}"
                )
            response = self.dest_client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
        except BaseException:
            self._abort_upload(bucket, key, upload_id)
            raise
        expected = multipart_etag(digests)
        return check_stored(response, expected, f"{expected} as its parts give")

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _upload_part(self, send, where, number, fetch, length, whole):
        """Stream one part from the source, returning its reader and checked ETag.

        A part that fails to arrive is read from the source and sent again, up to
        COPY_ATTEMPTS in all, so a dropped connection costs that part, not the object.
        """
        bucket, key = where
        for attempt in range(1, COPY_ATTEMPTS + 1):
            body = fetch() if length else io.BytesIO()
            reader = HashingReader(body, length, whole.copy() if whole else None)
            try:
                response = send(PartNumber=number, Body=reader, ContentLength=length)
            except Exception as err:  # pylint: disable=broad-except
                if attempt == COPY_ATTEMPTS:
                    raise
                classic.warning(
                    "    Retrying part %d of %s (attempt %d of %d): %s",
                    *(number, key, attempt + 1, COPY_ATTEMPTS, err),
                )
                copy_log.warning(
                    event(
                        "Part retry",
                        bucket=bucket,
                        key=key,
                        part=number,
                        attempt=attempt + 1,
                        wait=log_span(RETRY_DELAY * attempt),
                        error=err,
                    )
                )
                time.sleep(RETRY_DELAY * attempt)
                continue
            finally:
                body.close()
            check_stored(response, reader.md5.hexdigest(), f"part {number}'s MD5")
            return reader, response["ETag"]
        raise AssertionError("unreachable: the last attempt returns or raises")

    def _abort_upload(self, bucket: str, key: str, upload_id: str) -> None:
        try:
            self.dest_client.abort_multipart_upload(
                Bucket=bucket, Key=key, UploadId=upload_id
            )
        except Exception as err:  # pylint: disable=broad-except
            classic.warning(
                "    ⚠ Couldn't abort the multipart upload of %s: %s", key, err
            )
            copy_log.warning(
                event("Upload abort failed", bucket=bucket, key=key, error=err)
            )

    def delete_object(self, bucket: str, key: str) -> bool:
        """Remove object from destination."""
        try:
            self.dest_client.delete_object(Bucket=bucket, Key=key)
            classic.debug("    ✓ Deleted: %s", key)
            delete_log.debug(event("Deleted", bucket=bucket, key=key))
            return True
        except botocore.exceptions.ClientError as err:
            classic.error("    ✗ Failed to delete %s: %s", key, err)
            delete_log.error(
                event(
                    "Delete failed",
                    bucket=bucket,
                    key=key,
                    status_code=status_code(err),
                    error=err,
                )
            )
            return False

    @staticmethod
    def _format_bytes(num_bytes: int) -> str:
        """Convert bytes to human-readable format."""
        value = float(num_bytes)
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if value < 1024.0:
                return f"{value:.1f}{unit}"
            value /= 1024.0
        return f"{value:.1f}PB"

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Convert seconds to readable duration."""
        if seconds < 60:
            return f"{seconds:.0f}s"
        if seconds < 3600:
            return f"{seconds/60:.1f}m"
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        return f"{hours}h {minutes}m"

    def _calculate_differences(
        self,
        bucket: str,
        src_objects: Dict[str, Tuple[int, str]],
        dest_objects: Dict[str, Tuple[int, str]],
    ) -> Tuple[List[Tuple[str, int]], Set[str], int]:
        """Determine what to copy and delete, and total bytes to copy."""
        to_copy: List[Tuple[str, int]] = []
        to_delete: Set[str] = set()
        total_copy_bytes = 0

        for key, (size, etag) in src_objects.items():
            if key not in dest_objects:
                to_copy.append((key, size))
                total_copy_bytes += size
                classic.debug("    New file: %s (%s)", key, self._format_bytes(size))
                copy_log.debug(
                    event(
                        "To copy",
                        bucket=bucket,
                        key=key,
                        reason="new",
                        size=log_size(size),
                    )
                )
                continue
            dest_size, dest_etag = dest_objects[key]
            if dest_size != size:
                to_copy.append((key, size))
                total_copy_bytes += size
                classic.debug(
                    "    Changed: %s (src:%s != dst:%s)",
                    key,
                    self._format_bytes(size),
                    self._format_bytes(dest_size),
                )
                copy_log.debug(
                    event(
                        "To copy",
                        bucket=bucket,
                        key=key,
                        reason="size",
                        source_bytes=size,
                        destination_bytes=dest_size,
                    )
                )
            elif self.compare == "etag" and dest_etag != etag:
                to_copy.append((key, size))
                total_copy_bytes += size
                classic.debug(
                    "    Changed: %s (ETag src:%s != dst:%s)", key, etag, dest_etag
                )
                copy_log.debug(
                    event(
                        "To copy",
                        bucket=bucket,
                        key=key,
                        reason="etag",
                        source=etag,
                        destination=dest_etag,
                    )
                )

        if self.delete_extraneous:
            extra = set(dest_objects.keys()) - set(src_objects.keys())
            if extra:
                to_delete = extra
                classic.debug("  Files to delete: %d", len(to_delete))
                for k in list(to_delete)[:5]:
                    classic.debug("    - %s", k)
                if len(to_delete) > 5:
                    classic.debug("    ... and %d more", len(to_delete) - 5)
                if delete_log.isEnabledFor(logging.DEBUG):
                    for key in sorted(to_delete):
                        delete_log.debug(event("To delete", bucket=bucket, key=key))

        return to_copy, to_delete, total_copy_bytes

    def _run_parallel_copy(
        self,
        bucket_name: str,
        to_copy: List[Tuple[str, int]],
        total_copy_bytes: int,
    ) -> Tuple[int, int]:
        """Execute parallel object copies and return (success, failed)."""
        if not to_copy:
            return 0, 0

        classic.debug("  Starting parallel copy (%d workers)...", self.max_workers)
        copy_start = time.time()
        success = 0
        failed = 0
        unverified = 0

        with self._workers() as executor:
            completed = 0
            for outcome in self._each_result(
                executor,
                partial(self.copy_object, bucket_name),
                (key for key, _ in to_copy),
            ):
                completed += 1
                if outcome:
                    success += 1
                    self.stats["objects_copied"] += 1
                    if outcome == UNVERIFIED:
                        unverified += 1
                        self.stats["objects_unverified"] += 1
                else:
                    failed += 1
                    self.stats["errors"] += 1

                if completed % 50 == 0:
                    classic.debug(
                        "  Progress: %d/%d (%.0f%%) - %d ok, %d failed",
                        completed,
                        len(to_copy),
                        completed / len(to_copy) * 100,
                        success,
                        failed,
                    )
                    copy_log.debug(
                        event(
                            "Copy progress",
                            bucket=bucket_name,
                            done=completed,
                            total=len(to_copy),
                            failed=failed,
                        )
                    )

        copy_duration = time.time() - copy_start
        throughput = total_copy_bytes / copy_duration if copy_duration > 0 else 0.0
        classic.info(
            "  ✓ Copied %d objects in %.1fs (%s/s)",
            success,
            copy_duration,
            self._format_bytes(int(throughput)),
        )
        if unverified > 0:
            classic.warning("  ⚠ %d copies not verified against the source", unverified)
        if failed > 0:
            classic.warning("  ⚠ %d objects failed to copy", failed)

        return success, failed

    @contextmanager
    def _finishing(self, bucket: str, verifying: bool = False):
        """End a bucket's work with one Bucket finished line, however the work ends.

        The work fills in the dict it's given with what it found, such as the number
        of objects on the source.
        """
        started = time.monotonic()
        before = dict(self.stats)
        differences = sum(self.differences.values())
        found: dict = {}
        result = "failed"
        try:
            yield found
            result = "success"
        except (StopRequested, KeyboardInterrupt):
            result = "stopped"
            raise
        finally:
            done = {key: self.stats[key] - value for key, value in before.items()}
            differed = sum(self.differences.values()) > differences
            if result == "success" and (done["errors"] or differed):
                result = "failed"
            if result == "failed":
                self.buckets_failed += 1
            moved = {}
            if not verifying:
                moved = {
                    "copied": done["objects_copied"],
                    "deleted": done["objects_deleted"],
                    "size": log_size(done["bytes_transferred"]),
                }
            bucket_log.info(
                event(
                    "Bucket finished",
                    result=result,
                    bucket=bucket,
                    objects=found.get("objects"),
                    **moved,
                    errors=done["errors"] or None,
                    unverified=done["objects_unverified"] or None,
                    duration=log_span(time.monotonic() - started),
                )
            )

    def sync_bucket(
        self, bucket_name: str, bucket_num: int, total_buckets: int
    ) -> None:
        """Synchronize single bucket from source to destination."""
        classic.info("")
        classic.info("=" * 70)
        classic.info("[%d/%d]: %s", bucket_num, total_buckets, bucket_name)
        classic.info("=" * 70)
        with self._finishing(bucket_name) as found:
            self._sync_bucket(bucket_name, found)

    # pylint: disable-next=too-many-locals,too-many-branches,too-many-statements
    def _sync_bucket(self, bucket_name: str, found: dict) -> None:
        bucket_start = time.time()

        classic.debug("  Checking if bucket exists on destination...")
        exists = self.bucket_exists(bucket_name)
        if exists is None:
            classic.warning("  Skipping bucket due to HeadBucket failure")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return
        if exists:
            classic.debug("  Bucket already exists on destination")
        elif not self.create_bucket(bucket_name):
            classic.warning("  Skipping bucket due to creation failure")
            self.stats["buckets_skipped"] += 1
            return

        # Mirror nothing in a bucket whose listing on either side didn't finish. A
        # partial source listing would make the unlisted keys look extraneous, and a
        # partial destination listing would copy objects that are already there.
        src_objects = self.list_objects(self.source_client, bucket_name, "source")
        dest_objects = None
        if src_objects is not None:
            dest_objects = self.list_objects(
                self.dest_client, bucket_name, "destination"
            )
        if src_objects is None or dest_objects is None:
            classic.warning("  Skipping bucket due to listing failure")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return

        classic.info("  Source: %d objects", len(src_objects))
        classic.info("  Destination: %d objects", len(dest_objects))
        found["objects"] = len(src_objects)

        # Calculate differences
        classic.debug("  Calculating differences...")
        to_copy, to_delete, total_copy_bytes = self._calculate_differences(
            bucket_name, src_objects, dest_objects
        )
        bucket_log.debug(
            event(
                "Bucket compared",
                bucket=bucket_name,
                objects=len(src_objects),
                destination_objects=len(dest_objects),
                copies=len(to_copy),
                deletes=len(to_delete),
                size=log_size(total_copy_bytes),
            )
        )

        if not to_copy and not to_delete:
            classic.info("  ✓ Already synchronized (no changes needed)")
            self.stats["buckets_processed"] += 1
            bucket_duration = time.time() - bucket_start
            classic.debug("  Bucket processing time: %.1fs", bucket_duration)
            return

        classic.info(
            "  Actions: %d to copy (%s), %d to delete",
            len(to_copy),
            self._format_bytes(total_copy_bytes),
            len(to_delete),
        )

        success_copies, _failed_copies = self._run_parallel_copy(
            bucket_name, to_copy, total_copy_bytes
        )

        if to_delete and self._deletes_held(bucket_name, to_delete, dest_objects):
            to_delete = set()

        if to_delete:
            classic.debug(
                "  Starting parallel delete (%d workers)...", self.max_workers
            )
            delete_start = time.time()
            success_del = 0
            failed_del = 0

            with self._workers() as executor:
                for deleted in self._each_result(
                    executor, partial(self.delete_object, bucket_name), to_delete
                ):
                    if deleted:
                        success_del += 1
                        self.stats["objects_deleted"] += 1
                    else:
                        failed_del += 1
                        self.stats["errors"] += 1

            delete_duration = time.time() - delete_start
            classic.info(
                "  ✓ Deleted %d objects in %.1fs", success_del, delete_duration
            )
            if failed_del > 0:
                classic.warning("  ⚠ %d objects failed to delete", failed_del)

        bucket_duration = time.time() - bucket_start
        classic.info("  ✓ Bucket completed in %.1fs", bucket_duration)
        classic.debug(
            "  Bucket stats: copied=%d, deleted=%d, errors=%d",
            success_copies,
            self.stats["objects_deleted"],
            self.stats["errors"],
        )
        self.stats["buckets_processed"] += 1

    def _deletes_held(self, bucket: str, to_delete, dest_objects) -> bool:
        """Whether a bucket's deletes go over its delete limit, which holds them all back."""
        limit = self.max_delete_percent_by_bucket.get(bucket, self.max_delete_percent)
        if limit is None or len(to_delete) * 100 <= limit * len(dest_objects):
            return False
        classic.error(
            "  ✗ Not deleting %d of the %d objects at the destination: that's over "
            "its %d%% delete limit. Check the source, and if they should go, run "
            "once with --max-delete-percent 100",
            *(len(to_delete), len(dest_objects), limit),
        )
        bucket_log.error(
            event(
                "Deletes held back",
                bucket=bucket,
                deletes=len(to_delete),
                objects=len(dest_objects),
                limit=f"{limit}%",
                error="over the delete limit",
                hint="if they should go, run once with --max-delete-percent 100",
            )
        )
        self.stats["errors"] += 1
        return True

    def mirror_all_buckets(self) -> None:
        """Execute full mirror operation across all buckets."""
        classic.debug("=" * 70)
        classic.debug("BUCKET DISCOVERY")
        classic.debug("=" * 70)

        buckets = self.get_source_buckets()

        if buckets is None:
            return

        if not buckets:
            classic.warning("No buckets found to sync")
            log.warning(event("No buckets to mirror"))
            return

        classic.info("")
        classic.info("Starting synchronization of %d bucket(s)", len(buckets))
        classic.info(
            "Performance: %d workers, %s multipart threshold",
            self.max_workers,
            self._format_bytes(self.multipart_threshold),
        )

        for idx, bucket in enumerate(buckets, 1):
            self.sync_bucket(bucket, idx, len(buckets))

    def verify_all_buckets(self, check_metadata: bool) -> None:
        """Compare every selected bucket on both sides, writing nothing."""
        buckets = self.get_source_buckets()
        if not buckets:
            if buckets is not None:
                classic.warning("No buckets found to verify")
                log.warning(event("No buckets to verify"))
            return

        classic.info("")
        classic.info("Verifying %d bucket(s); nothing is written", len(buckets))
        for idx, bucket in enumerate(buckets, 1):
            self.verify_bucket(bucket, idx, len(buckets), check_metadata)

    def verify_bucket(
        self, bucket: str, bucket_num: int, total_buckets: int, check_metadata: bool
    ) -> None:
        """Report what differs between one bucket's source and destination."""
        classic.info("")
        classic.info("=" * 70)
        classic.info("[%d/%d]: %s", bucket_num, total_buckets, bucket)
        classic.info("=" * 70)
        with self._finishing(bucket, verifying=True) as listed:
            self._verify_bucket(bucket, check_metadata, listed)

    def _verify_bucket(self, bucket: str, check_metadata: bool, listed: dict) -> None:
        exists = self.bucket_exists(bucket)
        src = (
            None
            if exists is None
            else self.list_objects(self.source_client, bucket, "source")
        )
        dest: Optional[Dict[str, Tuple[int, str]]] = {}
        if src is not None and exists:
            dest = self.list_objects(self.dest_client, bucket, "destination")
        if src is None or dest is None:
            classic.warning("  Skipping bucket: it couldn't be checked in full")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return

        classic.info("  Source: %d objects", len(src))
        listed["objects"] = len(src)
        if exists:
            classic.info("  Destination: %d objects", len(dest))
        else:
            classic.warning("  ✗ Bucket missing on the destination")
            verify_log.error(event("Bucket missing", bucket=bucket, side="destination"))
            self.differences["missing_buckets"] += 1

        common = [key for key in src if key in dest]
        found = {
            "missing": [(key, {}) for key in src if key not in dest],
            "extra": [(key, {}) for key in dest if key not in src],
            "size": [
                (key, {"source": src[key][0], "destination": dest[key][0]})
                for key in common
                if src[key][0] != dest[key][0]
            ],
            "etag": [
                (key, {"source": src[key][1], "destination": dest[key][1]})
                for key in common
                if self.compare == "etag"
                and src[key][0] == dest[key][0]
                and src[key][1] != dest[key][1]
            ],
            "metadata": (
                self._metadata_differences(bucket, common) if check_metadata else []
            ),
        }
        self._report_found(bucket, found, check_metadata)
        if exists and not any(found.values()):
            classic.info("  ✓ Destination matches")
        self.stats["buckets_processed"] += 1
        self.stats["objects_checked"] += len(src)

    def _report_found(self, bucket: str, found: dict, check_metadata: bool) -> None:
        """Count and log each kind of difference in one bucket: the first five of each
        as warnings, the rest at debug, then the bucket's counts as an error."""
        descriptions = {
            "missing": "missing on the destination",
            "extra": "only on the destination",
            "size": "with a different size",
            "etag": "with a different ETag",
            "metadata": "with different metadata",
        }
        for kind, items in found.items():
            self.differences[kind] += len(items)
            lines = [self._difference_line(kind, key, seen) for key, seen in items]
            self._report_differences(descriptions[kind], sorted(lines))
            for index, (key, seen) in enumerate(sorted(items, key=lambda i: i[0])):
                verify_log.log(
                    logging.WARNING if index < 5 else logging.DEBUG,
                    object_differs(bucket, key, kind, seen),
                )
        if not any(found.values()):
            return
        counts = {kind: len(items) for kind, items in found.items()}
        verify_log.error(
            event(
                "Bucket differs",
                bucket=bucket,
                missing=counts["missing"],
                extra=counts["extra"],
                size_differs=counts["size"],
                etag_differs=counts["etag"] if self.compare == "etag" else None,
                metadata_differs=counts["metadata"] if check_metadata else None,
            )
        )

    def _difference_line(self, kind: str, key: str, seen: dict) -> str:
        """One difference as the classic output lists it."""
        if kind == "size":
            source = self._format_bytes(seen["source"])
            destination = self._format_bytes(seen["destination"])
            return f"{key} (src:{source} != dst:{destination})"
        if kind == "etag":
            return f"{key} (src:{seen['source']} != dst:{seen['destination']})"
        if kind == "metadata":
            return f"{key} ({', '.join(seen['headers'])})"
        return key

    def _report_differences(self, description: str, lines: List[str]) -> None:
        """Log how many of one kind of difference, the first five, then the rest."""
        if not lines:
            return
        classic.warning("  ✗ %d %s", len(lines), description)
        for line in lines[:5]:
            classic.warning("    - %s", line)
        if len(lines) > 5:
            classic.warning("    ... and %d more", len(lines) - 5)
            for line in lines[5:]:
                classic.debug("    - %s", line)

    def _metadata_differences(
        self, bucket: str, keys: List[str]
    ) -> List[Tuple[str, dict]]:
        """HEAD each key on both sides, returning the keys whose metadata differs and
        the headers that differ."""

        def compare(key: str) -> Optional[Tuple[str, dict]]:
            try:
                src = self.source_client.head_object(Bucket=bucket, Key=key)
                dest = self.dest_client.head_object(Bucket=bucket, Key=key)
            except (
                botocore.exceptions.BotoCoreError,
                botocore.exceptions.ClientError,
            ) as err:
                classic.error("    ✗ Failed to read the metadata of %s: %s", key, err)
                verify_log.error(
                    event(
                        "Metadata read failed",
                        bucket=bucket,
                        key=key,
                        status_code=status_code(err),
                        error=err,
                    )
                )
                with self._stats_lock:
                    self.stats["errors"] += 1
                return None
            differ = metadata_differences(metadata_of(src), metadata_of(dest))
            return (key, {"headers": differ}) if differ else None

        classic.debug("  Comparing metadata of %d objects...", len(keys))
        verify_log.debug(event("Comparing metadata", bucket=bucket, objects=len(keys)))
        with self._workers() as executor:
            return [line for line in self._each_result(executor, compare, keys) if line]

    def print_verify_summary(self, check_metadata: bool) -> bool:
        """Log the verify result as one line, returning whether everything matched."""
        found = sum(self.differences.values())
        if self.stats["errors"]:
            result = "INCOMPLETE"
        elif found:
            result = "MISMATCH"
        else:
            result = "MATCH"
        counts = dict(self.differences)
        if self.compare != "etag":
            counts["etag"] = "-"
        if not check_metadata:
            counts["metadata"] = "-"
        line = " ".join(
            [
                f"Verify: {result}",
                f"buckets={self.stats['buckets_processed']}",
                f"objects={self.stats['objects_checked']}",
                *(f"{name}={count}" for name, count in counts.items()),
                f"errors={self.stats['errors']}",
            ]
        )

        classic.info("")
        classic.info("=" * 70)
        classic.info("VERIFY SUMMARY")
        classic.info("=" * 70)
        duration = time.time() - self.stats["start_time"]
        classic.info("Duration: %.1fs (%s)", duration, self._format_duration(duration))
        if result == "MATCH":
            classic.info("%s", line)
        else:
            classic.error("%s", line)
        classic.info("=" * 70)
        return result == "MATCH"

    def print_summary(self) -> None:
        """Generate and log final summary report."""
        duration = time.time() - self.stats["start_time"]

        classic.info("")
        classic.info("=" * 70)
        classic.info("FINAL SUMMARY")
        classic.info("=" * 70)
        classic.info(
            "Started:  %s",
            datetime.fromtimestamp(self.stats["start_time"]).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        )
        classic.info("Finished: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        classic.info("Duration: %.1fs (%s)", duration, self._format_duration(duration))
        classic.info("")
        classic.info("Buckets:")
        classic.info("  - Processed: %d", self.stats["buckets_processed"])
        classic.info("  - Created:   %d", self.stats["buckets_created"])
        if self.stats["buckets_skipped"] > 0:
            classic.info("  - Skipped:   %d", self.stats["buckets_skipped"])
        classic.info("")
        classic.info("Objects:")
        classic.info("  - Copied:    %d", self.stats["objects_copied"])
        if self.stats["objects_unverified"] > 0:
            classic.warning(
                "    ⚠ %d of them not verified against the source",
                self.stats["objects_unverified"],
            )
        classic.info("  - Deleted:   %d", self.stats["objects_deleted"])
        classic.info("")
        classic.info(
            "Data transferred: %s",
            self._format_bytes(self.stats["bytes_transferred"]),
        )

        if duration > 0 and self.stats["bytes_transferred"] > 0:
            throughput = self.stats["bytes_transferred"] / duration
            classic.info(
                "Average throughput: %s/s",
                self._format_bytes(int(throughput)),
            )

        classic.info("")
        if self.stats["errors"] > 0:
            classic.warning("⚠ Errors encountered: %d", self.stats["errors"])
            classic.info("Status: COMPLETED WITH ERRORS")
        else:
            classic.info("✓ Status: COMPLETED SUCCESSFULLY")

        classic.info("=" * 70)

    def run(self, verify: bool, check_metadata: bool) -> int:
        """Check both endpoints, then mirror or verify, returning the exit code."""
        if not self.verify_connections():
            classic.error("Connection verification failed - aborting")
            return 1
        if verify:
            self.verify_all_buckets(check_metadata)
            return 0 if self.print_verify_summary(check_metadata) else 1
        self.mirror_all_buckets()
        self.print_summary()
        return 1 if self.stats["errors"] > 0 else 0

    def finished_fields(self, verify: bool, check_metadata: bool) -> dict:
        """The run's numbers for its Run finished line."""
        fields = {"buckets": self.buckets_selected, "failed": self.buckets_failed}
        if verify:
            counts = self.differences
            return fields | {
                "objects": self.stats["objects_checked"],
                "missing_buckets": counts["missing_buckets"],
                "missing": counts["missing"],
                "extra": counts["extra"],
                "size_differs": counts["size"],
                "etag_differs": counts["etag"] if self.compare == "etag" else None,
                "metadata_differs": counts["metadata"] if check_metadata else None,
            }
        return fields | {
            "copied": self.stats["objects_copied"],
            "unverified": self.stats["objects_unverified"] or None,
            "deleted": self.stats["objects_deleted"],
            "size": log_size(self.stats["bytes_transferred"]),
        }


def console_level_for(args: argparse.Namespace) -> int:
    """The lowest level the console shows for these flags."""
    if args.quiet:
        return logging.ERROR
    if args.debug:
        return logging.DEBUG
    return logging.INFO


def setup_logging(args: argparse.Namespace, verify: bool) -> str:
    """Send the run's lines to the console in the format --log-format or
    S3MIRROR_LOG_FORMAT names, and return that format.

    Info and debug lines go to standard output, warnings and errors to standard error.
    classic is the output from before the shared format, all on standard output.
    """
    chosen = args.log_format or os.environ.get("S3MIRROR_LOG_FORMAT", "")
    chosen = chosen.strip().lower() or "console"
    console_level = console_level_for(args)
    libraries = [logging.getLogger(name) for name in (*S3_LIBRARIES, "py.warnings")]
    for logger in (log, classic, *libraries):
        logger.handlers.clear()

    if chosen == "classic":
        log.setLevel(logging.CRITICAL + 1)
        classic.disabled = False
        classic.propagate = False
        classic.setLevel(logging.DEBUG)
        console_handler = logging.StreamHandler(sys.stdout)
        # Before the shared format, a log file kept the console to errors.
        console_handler.setLevel(
            logging.ERROR if args.log_file and not args.debug else console_level
        )
        if args.debug:
            console_format = ColoredFormatter("[%(levelname)s] %(message)s")
        else:
            console_format = logging.Formatter("%(message)s")
        console_handler.setFormatter(console_format)
        classic.addHandler(console_handler)
        for logger in libraries:
            logger.setLevel(logging.NOTSET)
            logger.propagate = True
        logging.captureWarnings(False)
        return chosen

    classic.disabled = True
    LogFormat.component = "verify" if verify else "sync"
    out = logging.StreamHandler(sys.stdout)
    out.addFilter(lambda record: record.levelno < logging.WARNING)
    out.setLevel(console_level)
    err = logging.StreamHandler(sys.stderr)
    err.setLevel(max(console_level, logging.WARNING))
    for handler in (out, err):
        handler.setFormatter(
            LogFormat(json_lines=chosen == "json", journal=on_journal(handler.stream))
        )
    log.setLevel(logging.DEBUG if args.log_file else console_level)
    log.propagate = False
    for logger in (log, *libraries):
        logger.addHandler(out)
        logger.addHandler(err)
    for logger in libraries:
        logger.setLevel(logging.WARNING)
        logger.propagate = False
    logging.captureWarnings(True)
    if chosen not in (*LOG_FORMATS, "classic"):
        log.warning(
            event("Unknown S3MIRROR_LOG_FORMAT, logging as console", log_format=chosen)
        )
    return chosen


def open_log_file(args: argparse.Namespace, chosen: str) -> None:
    """With --log-file, append every line, debug included, to the file as well."""
    if not args.log_file:
        return
    try:
        file_handler = logging.FileHandler(args.log_file, mode="a")
    except OSError as err:
        # The classic output keeps the traceback it printed before 1.4.0.
        if chosen == "classic":
            raise
        log.error(
            event("Log file unusable", path=args.log_file, error=err.strerror or err)
        )
        sys.exit(1)
    file_handler.setLevel(logging.DEBUG)
    if chosen != "classic":
        file_handler.setFormatter(LogFormat(json_lines=chosen == "json"))
        for name in (log.name, *S3_LIBRARIES, "py.warnings"):
            logging.getLogger(name).addHandler(file_handler)
        return
    file_format = logging.Formatter(
        "%(asctime)s [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler.setFormatter(file_format)
    classic.addHandler(file_handler)

    classic.info("")
    classic.info("#" * 70)
    classic.info("# NEW SESSION: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    classic.info("#" * 70)


class ConfigError(ValueError):
    """Config values s3mirror won't run with, one problem per line.

    report, when given, is what the classic output prints in place of the problems.
    """

    def __init__(self, problems, report: Optional[str] = None):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        self.classic_report = report
        super().__init__("\n".join(self.problems))

    def report(self, path) -> str:
        """The message for standard error: one line, or one line per problem."""
        if self.classic_report:
            return self.classic_report
        heading = (
            f"Error: Invalid config in {path}" if path else "Error: Invalid config"
        )
        if len(self.problems) == 1:
            return f"{heading}: {self.problems[0]}"
        return "\n  ".join([f"{heading}:", *self.problems])


def config_bool(value, name: str) -> bool:
    """Read a boolean config value: a real boolean, or the string true or false.

    Anything else is an error rather than a truth test, because a quoted "false" is
    a non-empty string, and reading it as true would leave deletion on.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ConfigError(f"{name} must be true or false, not {value!r}")


def _unknown_key(name: str, known) -> str:
    """The problem for a key s3mirror doesn't know, with the likely intended one."""
    problem = f"{name} isn't a config key"
    prefix, _, key = name.rpartition(".")
    match = difflib.get_close_matches(key, sorted(known), n=1)
    if match:
        problem += f"; did you mean {prefix + '.' if prefix else ''}{match[0]}?"
    return problem


def _check_endpoint(
    side: str, section: dict, problems: List[str], from_env: Dict[str, str]
) -> None:
    """Check one side's endpoint and credentials.

    `from_env` maps a dotted key to the environment variable that set it, so a
    problem with that value names the variable.
    """
    for key in ("endpoint_url", "aws_access_key_id", "aws_secret_access_key"):
        value = section[key]
        name = from_env.get(f"{side}.{key}")
        if name and not value.strip():
            problems.append(f"{name} is set but empty")
        elif value is not None and (not isinstance(value, str) or not value.strip()):
            problems.append(f"{side}.{key} must be a string, or null, not {value!r}")
    url = section["endpoint_url"]
    if isinstance(url, str) and not url.lower().startswith(("http://", "https://")):
        name = from_env.get(f"{side}.endpoint_url", f"{side}.endpoint_url")
        problems.append(
            f"{name} must be a URL starting with http:// or https://, not {url!r}"
        )
    region = section["region_name"]
    if region is not None and (not isinstance(region, str) or not region.strip()):
        problems.append(f"{side}.region_name must be a string, or null, not {region!r}")
    if (section["aws_access_key_id"] is None) != (
        section["aws_secret_access_key"] is None
    ):
        problems.append(
            f"{side}.aws_access_key_id and {side}.aws_secret_access_key must both be "
            "set, or both be null to use boto3's credential chain"
        )


def _check_verify_ssl(side: str, section: dict, problems: List[str]) -> None:
    """Read verify_ssl: a boolean, the string true or false, or a CA bundle path."""
    verify = section["verify_ssl"]
    if isinstance(verify, bool):
        return
    expected = f"{side}.verify_ssl must be true, false or the path to a CA bundle"
    if not isinstance(verify, str) or not verify.strip():
        problems.append(f"{expected}, not {verify!r}")
    elif verify.strip().lower() in {"true", "false"}:
        section["verify_ssl"] = verify.strip().lower() == "true"
    elif not Path(verify).exists():
        problems.append(f"{expected}, and {verify!r} doesn't exist")


def is_percent(value) -> bool:
    """Whether a delete limit is a whole number from 1 to 100, or None for none."""
    return value is None or (
        isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100
    )


def _check_sync(sync: dict, problems: List[str]) -> None:
    """Read the booleans strictly, and check the bucket lists, limits and compare mode."""
    for key in ("delete_extraneous", "verify_checksums"):
        try:
            sync[key] = config_bool(sync[key], f"sync.{key}")
        except ConfigError as err:
            problems.extend(err.problems)
    for key in ("include_buckets", "exclude_buckets"):
        buckets = sync[key]
        if not isinstance(buckets, list) or not all(
            isinstance(bucket, str) and bucket for bucket in buckets
        ):
            problems.append(
                f"sync.{key} must be a list of bucket names, not {buckets!r}"
            )
    if not is_percent(sync["max_delete_percent"]):
        problems.append(
            "sync.max_delete_percent must be a whole number from 1 to 100, or null, "
            f"not {sync['max_delete_percent']!r}"
        )
    by_bucket = sync["max_delete_percent_by_bucket"]
    if not isinstance(by_bucket, dict) or not all(
        isinstance(name, str) and name and is_percent(limit)
        for name, limit in by_bucket.items()
    ):
        problems.append(
            "sync.max_delete_percent_by_bucket must map bucket names to a whole "
            f"number from 1 to 100, or null, not {by_bucket!r}"
        )
    compare = sync["compare"]
    if isinstance(compare, str) and compare.strip().lower() in COMPARE_MODES:
        sync["compare"] = compare.strip().lower()
    else:
        problems.append(f"sync.compare must be etag or size, not {compare!r}")


def _check_sections(config: dict, problems: List[str]) -> Dict[str, dict]:
    """Check every section and key is one s3mirror knows, returning the mappings."""
    problems += [
        _unknown_key(name, DEFAULT_CONFIG)
        for name in config
        if name not in DEFAULT_CONFIG
    ]
    sections = {}
    for name, defaults in DEFAULT_CONFIG.items():
        section = config.get(name)
        if not isinstance(section, dict):
            problems.append(f"{name} must be a mapping of keys, not {section!r}")
            continue
        sections[name] = section
        problems += [
            _unknown_key(f"{name}.{key}", defaults)
            for key in section
            if key not in defaults
        ]
    return sections


def _check_performance(performance: dict, problems: List[str]) -> None:
    """Every performance value is a count or a size, so a whole number above 0."""
    for key in DEFAULT_CONFIG["performance"]:
        value = performance[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            problems.append(
                f"performance.{key} must be a whole number of at least 1, not {value!r}"
            )


def validate_config(config: dict, from_env: Optional[Dict[str, str]] = None) -> dict:
    """Check the merged config, normalising the values it accepts.

    Raises ConfigError listing every problem, so a config that s3mirror would
    otherwise misread, ignore part of, or fail on halfway through a run never gets
    as far as connecting.
    """
    problems: List[str] = []
    sections = _check_sections(config, problems)
    for side in ("source", "destination"):
        if side in sections:
            _check_endpoint(side, sections[side], problems, from_env or {})
            _check_verify_ssl(side, sections[side], problems)
    if "performance" in sections:
        _check_performance(sections["performance"], problems)
    if "sync" in sections:
        _check_sync(sections["sync"], problems)

    if problems:
        raise ConfigError(problems)
    return config


def apply_environment(config: dict, environ) -> Dict[str, str]:
    """Set the endpoints and keys the S3MIRROR_* variables give, over the file's.

    Returns which dotted keys came from which variable, so validation can name the
    variable in a problem. A section that isn't a mapping is left for validation.
    """
    from_env = {}
    for name, (side, key) in ENVIRONMENT.items():
        if name in environ and isinstance(config.get(side), dict):
            config[side][key] = environ[name]
            from_env[f"{side}.{key}"] = name
    return from_env


def load_config(config_path: Optional[str], environ=None) -> dict:
    """Load configuration from file or use defaults, then apply the environment."""
    environ = os.environ if environ is None else environ
    try:
        if config_path:
            config = read_config_file(config_path)
        else:
            config = deepcopy(DEFAULT_CONFIG)
        return validate_config(config, apply_environment(config, environ))
    except ConfigError as err:
        if not classic.disabled:
            print(err.report(config_path), file=sys.stderr)
        for problem in err.problems:
            log.error(event("Config unusable", file=config_path, error=problem))
        sys.exit(1)


def read_config_file(config_path: str) -> dict:
    """The config file merged over the defaults, raising ConfigError if it can't be read."""
    config_file = Path(config_path)

    if not config_file.exists():
        raise ConfigError(
            "file not found", f"Error: Config file not found: {config_path}"
        )

    load = {".json": json.load, ".yaml": yaml.safe_load, ".yml": yaml.safe_load}.get(
        config_file.suffix.lower()
    )
    try:
        with open(config_file, "r", encoding="utf-8") as file:
            user_config = load(file) if load else None
    except Exception as err:  # pylint: disable=broad-except
        raise ConfigError(str(err), f"Error loading config file: {err}") from None
    if not load:
        raise ConfigError(
            "not a .yaml, .yml or .json file",
            "Error: Unsupported config format. Use .yaml, .yml or .json",
        )

    if user_config is None:
        user_config = {}

    if not isinstance(user_config, dict):
        raise ConfigError(
            "no top-level mapping",
            "Error: Config file must contain a top-level mapping",
        )

    config = deepcopy(DEFAULT_CONFIG)
    for key, value in user_config.items():
        if isinstance(config.get(key), dict) and isinstance(value, dict):
            config[key].update(value)
        else:
            config[key] = value

    return config


def redacted_config(config: dict) -> dict:
    """A copy of the config that's safe to print, for --show-config."""
    display_config = json.loads(json.dumps(config))
    for side in ("source", "destination"):
        section = display_config[side]
        section["aws_access_key_id"] = redact_key_id(section["aws_access_key_id"])
        section["aws_secret_access_key"] = "***REDACTED***"
    return display_config


def tls_verified(verify) -> bool:
    """Whether boto3 checks certificates when given this verify_ssl value."""
    return verify is None or bool(verify)


def bucket_arg(value: str) -> str:
    """Parse a --bucket value, which can't be empty."""
    if not value.strip():
        raise argparse.ArgumentTypeError("must be a bucket name")
    return value


def percent_arg(value: str) -> int:
    """Parse a --max-delete-percent value, a whole number from 1 to 100."""
    try:
        parsed = int(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError("must be a whole number") from err
    if not is_percent(parsed):
        raise argparse.ArgumentTypeError("must be from 1 to 100")
    return parsed


def positive_int(value: str) -> int:
    """Parse an argparse value that must be a positive integer."""
    try:
        parsed = int(value)
    except ValueError as err:
        raise argparse.ArgumentTypeError("must be an integer") from err

    if parsed < 1:
        raise argparse.ArgumentTypeError("must be greater than zero")

    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser, without parsing anything."""
    parser = argparse.ArgumentParser(
        description="S3 Bucket Mirror - Professional bucket synchronization",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Normal operation (console output)
  %(prog)s --config /etc/s3mirror.yaml

  # Try it first without deleting anything, showing every decision
  %(prog)s --config /etc/s3mirror.yaml --no-delete --debug

  # Silent mode for cron
  %(prog)s --config /etc/s3mirror.yaml --quiet

  # Log to file (only errors on the console, everything in the file)
  %(prog)s --config /etc/s3mirror.yaml --quiet --log-file /var/log/s3mirror.log

  # Log to file with debug console output too
  %(prog)s --config /etc/s3mirror.yaml --debug --log-file /var/log/s3mirror.log

  # Mirror one bucket, then check the copy without writing anything
  %(prog)s --config /etc/s3mirror.yaml --bucket app-data
  %(prog)s --config /etc/s3mirror.yaml --bucket app-data --verify-metadata
        """,
    )

    parser.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help="Configuration file path (.yaml, .yml or .json)",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Quiet mode - only errors (for cron)",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Debug mode - verbose output",
    )
    parser.add_argument(
        "-l",
        "--log-file",
        metavar="FILE",
        help="Log to file as well, debug included",
    )
    parser.add_argument(
        "--log-format",
        choices=("console", "json", "classic"),
        metavar="FORMAT",
        help="console (the default), json, or classic for the older banner-style "
        "output; S3MIRROR_LOG_FORMAT sets it too",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=positive_int,
        metavar="N",
        help="Number of parallel workers (default: max_workers, 20 if unset)",
    )
    parser.add_argument(
        "--bucket",
        action="append",
        type=bucket_arg,
        metavar="NAME",
        dest="buckets",
        help="Mirror only this bucket; repeat for more (replaces include_buckets)",
    )
    parser.add_argument(
        "--no-delete",
        action="store_true",
        help="Don't delete extraneous files from destination",
    )
    parser.add_argument(
        "--max-delete-percent",
        type=percent_arg,
        metavar="N",
        help="Hold back a bucket's deletes when they'd remove over N%% of what the "
        "destination holds, for every bucket this run (100 allows any)",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Compare source and destination, writing nothing; exit 1 on a difference",
    )
    parser.add_argument(
        "--verify-metadata",
        action="store_true",
        help="Like --verify, and compare every object's metadata too",
    )
    parser.add_argument(
        "--show-config",
        action="store_true",
        help="Display configuration and exit",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"S3 Mirror v{__version__}",
    )

    return parser


def parse_arguments() -> argparse.Namespace:
    """Parse command-line arguments."""
    return build_parser().parse_args()


def apply_flags(config: dict, args: argparse.Namespace) -> dict:
    """Apply the flags that override config values for this run."""
    if args.workers is not None:
        config["performance"]["max_workers"] = args.workers
    if args.no_delete:
        config["sync"]["delete_extraneous"] = False
    if args.max_delete_percent is not None:
        config["sync"]["max_delete_percent"] = args.max_delete_percent
        config["sync"]["max_delete_percent_by_bucket"] = {}
    if args.buckets:
        config["sync"]["include_buckets"] = args.buckets
    return config


def delete_limit(sync: dict) -> str:
    """The delete limit as the Run started line gives it, with any per-bucket limits."""
    if not sync["delete_extraneous"]:
        return "deletes off"

    def percent(limit) -> str:
        return "none" if limit is None else f"{limit}%"

    by_limit: Dict[str, List[str]] = {}
    for bucket, limit in sync["max_delete_percent_by_bucket"].items():
        by_limit.setdefault(percent(limit), []).append(bucket)
    text = percent(sync["max_delete_percent"])
    if by_limit:
        overrides = "; ".join(
            f"{limit} for {', '.join(buckets)}" for limit, buckets in by_limit.items()
        )
        text += f" ({overrides})"
    return text


def run_settings(config: dict, verify: bool, check_metadata: bool) -> dict:
    """The settings a run's Run started line gives, after its build."""
    sync = config["sync"]
    excluded = set(sync["exclude_buckets"])
    named = [b for b in dict.fromkeys(sync["include_buckets"]) if b not in excluded]
    settings = {
        "build": __version__,
        "source": config["source"]["endpoint_url"] or "AWS",
        "destination": config["destination"]["endpoint_url"] or "AWS",
        "buckets": len(named) if sync["include_buckets"] else "all on the source",
        "workers": config["performance"]["max_workers"],
    }
    if verify:
        compared = ["keys", "sizes"]
        compared += ["ETags"] if sync["compare"] == "etag" else []
        compared += ["metadata"] if check_metadata else []
        settings["verify"] = f"{', '.join(compared[:-1])} and {compared[-1]}"
        return settings
    return settings | {
        "delete_limit": delete_limit(sync),
        "compare": sync["compare"],
        "verify": "checksums" if sync["verify_checksums"] else "off",
    }


def warn_unverified_tls(config: dict) -> None:
    """Say once per endpoint that its certificates aren't checked.

    urllib3 warns on every request made without certificate checks, so its warnings
    are turned off, and only for an endpoint that really has them off: botocore
    verifies when verify is None, and a CA bundle path verifies too.
    """
    unverified = [
        label
        for label in ("source", "destination")
        if not tls_verified(config[label].get("verify_ssl", True))
    ]
    if unverified:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    for label in unverified:
        classic.warning("⚠ TLS certificate verification is off for the %s", label)
        log.warning(event("TLS verification off", side=label))


def main():
    """Main application entry point."""
    args = parse_arguments()
    verify = args.verify or args.verify_metadata
    chosen = setup_logging(args, verify)

    config = apply_flags(load_config(args.config), args)

    if args.show_config:
        print(json.dumps(redacted_config(config), indent=2))
        sys.exit(0)

    open_log_file(args, chosen)

    classic.info("=" * 70)
    classic.info("S3 BUCKET MIRROR")
    classic.info("Session started: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    classic.info("=" * 70)
    log.info(
        event(
            "Run started",
            version=__version__,
            **run_settings(config, verify, args.verify_metadata),
        )
    )

    warn_unverified_tls(config)

    # SIGTERM, from kill, systemctl stop or docker stop, is handled like Ctrl+C.
    # Without a handler it ends the run mid-transfer, and in a container, where
    # s3mirror is process 1, the kernel ignores it altogether.
    previous = {
        signum: signal.signal(signum, _stop_on_signal)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    started = time.monotonic()
    mirror = None
    try:
        mirror = S3Mirror(config)
        code = mirror.run(verify, args.verify_metadata)
    except (StopRequested, KeyboardInterrupt) as stop:
        signum = getattr(stop, "signum", signal.SIGINT)
        if signum == signal.SIGINT:
            classic.warning("\n\nOperation cancelled by user (Ctrl+C)")
        else:
            classic.warning("Operation stopped by %s", signal.Signals(signum).name)
        log.error(event("Stopped", signal=signal.Signals(signum).name))
        code = 128 + signum
    except Exception as err:  # pylint: disable=broad-except
        classic.exception("FATAL ERROR: %s", err)
        unexpected(log, err)
        code = 1
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    fields = mirror.finished_fields(verify, args.verify_metadata) if mirror else {}
    result = {0: "success", 1: "failed"}.get(code, "stopped")
    log_finished("Run finished", started, {"result": result, **fields})
    sys.exit(code)


if __name__ == "__main__":
    main()
