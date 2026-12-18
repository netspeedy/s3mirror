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
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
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

__version__ = "1.2.3"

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
    logging.getLogger("s3mirror").warning(
        "Stopping now, without waiting for the transfers in progress"
    )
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


class S3Mirror:  # pylint: disable=too-many-instance-attributes
    """High-performance S3 bucket mirroring engine."""

    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.logger = logger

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

        self.logger.debug("=" * 70)
        self.logger.debug("INITIALIZATION")
        self.logger.debug("=" * 70)
        self.logger.debug("Source endpoint: %s", config["source"]["endpoint_url"])
        self.logger.debug("Source region: %s", config["source"]["region_name"])
        self.logger.debug(
            "Source access key: %s",
            redact_key_id(config["source"]["aws_access_key_id"]),
        )
        self.logger.debug(
            "Destination endpoint: %s",
            config["destination"]["endpoint_url"],
        )
        self.logger.debug(
            "Destination region: %s", config["destination"]["region_name"]
        )
        self.logger.debug(
            "Destination access key: %s",
            redact_key_id(config["destination"]["aws_access_key_id"]),
        )
        self.logger.debug("Max workers: %d", self.max_workers)
        self.logger.debug(
            "Multipart threshold: %s", self._format_bytes(self.multipart_threshold)
        )
        self.logger.debug(
            "Multipart chunk size: %s", self._format_bytes(self.multipart_chunksize)
        )
        self.logger.debug("Max concurrency: %d", self.max_concurrency)
        self.logger.debug("Connection pool: %d", self.max_pool_connections)
        self.logger.debug("Delete extraneous: %s", self.delete_extraneous)
        self.logger.debug("Compare: %s", self.compare)
        self.logger.debug("Verify checksums: %s", self.verify_checksums)
        self.logger.debug("")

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
                self.logger.warning(
                    "  Stopping: dropping the queued work and waiting for the "
                    "transfers already running"
                )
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

        self.logger.debug("Creating %s client...", label)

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
        self.logger.debug("=" * 70)
        self.logger.debug("CONNECTION VERIFICATION")
        self.logger.debug("=" * 70)

        if self.include_buckets:
            return self._check_named_buckets()

        # Test source
        self.logger.debug("Testing SOURCE: %s", self.config["source"]["endpoint_url"])
        try:
            response = self.source_client.list_buckets()
            bucket_count = len(response["Buckets"])
            self.logger.info(
                "✓ Source connected successfully (%d buckets)", bucket_count
            )
            self.logger.debug(
                "  Response metadata: %s",
                response["ResponseMetadata"]["HTTPStatusCode"],
            )
            if bucket_count > 0:
                bucket_names = [b["Name"] for b in response["Buckets"][:5]]
                self.logger.debug("  Sample buckets: %s", ", ".join(bucket_names))
                if bucket_count > 5:
                    self.logger.debug("  ... and %d more", bucket_count - 5)
        except botocore.exceptions.ClientError as err:
            self.logger.error("✗ Source connection FAILED")
            self.logger.error("  Error code: %s", err.response["Error"]["Code"])
            self.logger.error("  Error message: %s", err.response["Error"]["Message"])
            self.logger.error(
                "  HTTP status: %s",
                err.response["ResponseMetadata"]["HTTPStatusCode"],
            )
            return False
        except Exception as err:  # pylint: disable=broad-except
            self.logger.error("✗ Source connection error: %s", err)
            return False

        # Test destination
        self.logger.debug(
            "Testing DESTINATION: %s", self.config["destination"]["endpoint_url"]
        )
        try:
            response = self.dest_client.list_buckets()
            bucket_count = len(response["Buckets"])
            self.logger.info(
                "✓ Destination connected successfully (%d buckets)", bucket_count
            )
            self.logger.debug(
                "  Response metadata: %s",
                response["ResponseMetadata"]["HTTPStatusCode"],
            )
        except botocore.exceptions.ClientError as err:
            self.logger.error("✗ Destination connection FAILED")
            self.logger.error("  Error code: %s", err.response["Error"]["Code"])
            self.logger.error("  Error message: %s", err.response["Error"]["Message"])
            self.logger.error(
                "  HTTP status: %s",
                err.response["ResponseMetadata"]["HTTPStatusCode"],
            )
            return False
        except Exception as err:  # pylint: disable=broad-except
            self.logger.error("✗ Destination connection error: %s", err)
            return False

        self.logger.debug("")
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
                self.logger.error("✗ Source bucket not found: %s", bucket)
            elif exists is None:
                self.logger.error(
                    "✗ Source bucket %s can't be checked: %s", bucket, err
                )
            source_ok = source_ok and bool(exists)
        if source_ok:
            self.logger.info(
                "✓ Source connected successfully (%d named buckets found)",
                len(self.named_buckets),
            )

        dest_ok = True
        present = 0
        for bucket in self.named_buckets:
            exists, err = self._bucket_state(self.dest_client, bucket)
            if exists is None:
                self.logger.error(
                    "✗ Destination bucket %s can't be checked: %s", bucket, err
                )
                dest_ok = False
            present += bool(exists)
        if dest_ok:
            self.logger.info(
                "✓ Destination connected successfully (%d of %d named buckets there)",
                present,
                len(self.named_buckets),
            )
        self.logger.debug("")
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
                self.logger.error("Failed to list source buckets: %s", err)
                self.stats["errors"] += 1
                return None
            all_buckets = [b["Name"] for b in response["Buckets"]]

        buckets = [b for b in all_buckets if b not in self.exclude_buckets]

        if self.exclude_buckets:
            excluded = [b for b in all_buckets if b in self.exclude_buckets]
            if excluded:
                self.logger.info(
                    "Excluding %d bucket(s): %s", len(excluded), ", ".join(excluded)
                )
                self.logger.debug("  Excluded buckets: %s", excluded)

        self.logger.debug("Total buckets to sync: %d", len(buckets))
        return buckets

    def bucket_exists(self, bucket_name: str) -> Optional[bool]:
        """Check whether the bucket exists on the destination.

        Only a 404 means it doesn't. Anything else, such as a 403 for a bucket the
        credential can't see, returns None, because creating a bucket on the strength
        of it would be a guess.
        """
        exists, err = self._bucket_state(self.dest_client, bucket_name)
        if exists is None:
            self.logger.error("  ✗ Failed to check bucket on destination: %s", err)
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
            self.logger.debug(
                "  Creating bucket on destination in %s...",
                region or "the default region",
            )
            self.dest_client.create_bucket(**params)
            self.logger.info("  ✓ Created bucket: %s", bucket_name)
            self.stats["buckets_created"] += 1
            return True
        except botocore.exceptions.ClientError as err:
            self.logger.error("  ✗ Failed to create bucket: %s", err)
            self.logger.debug("    Error details: %s", err.response)
            self.stats["errors"] += 1
            return False
        except botocore.exceptions.BotoCoreError as err:
            self.logger.error("  ✗ Failed to create bucket: %s", err)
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
        self.logger.debug("  Listing %s objects...", label)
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
            self.logger.error(
                "  Failed to list objects in %s on the %s: %s", bucket_name, label, err
            )
            self.logger.debug(
                "    Listed %d objects across %d page(s) before the failure",
                len(objects),
                page_count,
            )
            return None

        self.logger.debug(
            "    Found %d objects across %d page(s)", len(objects), page_count
        )

        if objects:
            sizes = [size for size, _ in objects.values()]
            total_size = sum(sizes)
            avg_size = total_size / len(sizes)
            self.logger.debug("    Total size: %s", self._format_bytes(total_size))
            self.logger.debug("    Average size: %s", self._format_bytes(int(avg_size)))
            self.logger.debug("    Largest: %s", self._format_bytes(max(sizes)))
            self.logger.debug("    Smallest: %s", self._format_bytes(min(sizes)))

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
                    self.logger.error("    ✗ Failed to copy %s: %s", key, err)
                    if self.verify_checksums and digest_error(err):
                        self.logger.error(
                            "      If this store's ETags aren't MD5s of the content, "
                            "set sync.verify_checksums to false"
                        )
                    return None
                self.logger.warning(
                    "    Retrying %s (attempt %d of %d): %s",
                    key,
                    attempt + 1,
                    COPY_ATTEMPTS,
                    err,
                )
                time.sleep(RETRY_DELAY * attempt)
                continue

            with self._stats_lock:
                self.stats["bytes_transferred"] += size
            self.logger.debug("    ✓ %s [%s]", key, self._format_bytes(size))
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
            self.logger.warning(
                "    ⚠ %s: its Expires header, %r, isn't a date, so it isn't copied",
                key,
                head["ExpiresString"],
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
            self.logger.warning(
                "    ⚠ %s is over 5 GiB, too big for one PUT, so its copy has a "
                "multipart ETag; its MD5 matched the source's",
                key,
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
        self.logger.warning(
            "    ⚠ %s: copied, but %s, so the copy isn't verified against the "
            "source (source ETag %s, copy %s)",
            key,
            reason,
            source_etag,
            copied,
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
                    send, key, number, fetch, length, whole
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
    def _upload_part(self, send, key, number, fetch, length, whole):
        """Stream one part from the source, returning its reader and checked ETag.

        A part that fails to arrive is read from the source and sent again, up to
        COPY_ATTEMPTS in all, so a dropped connection costs that part, not the object.
        """
        for attempt in range(1, COPY_ATTEMPTS + 1):
            body = fetch() if length else io.BytesIO()
            reader = HashingReader(body, length, whole.copy() if whole else None)
            try:
                response = send(PartNumber=number, Body=reader, ContentLength=length)
            except Exception as err:  # pylint: disable=broad-except
                if attempt == COPY_ATTEMPTS:
                    raise
                self.logger.warning(
                    "    Retrying part %d of %s (attempt %d of %d): %s",
                    *(number, key, attempt + 1, COPY_ATTEMPTS, err),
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
            self.logger.warning(
                "    ⚠ Couldn't abort the multipart upload of %s: %s", key, err
            )

    def delete_object(self, bucket: str, key: str) -> bool:
        """Remove object from destination."""
        try:
            self.dest_client.delete_object(Bucket=bucket, Key=key)
            self.logger.debug("    ✓ Deleted: %s", key)
            return True
        except botocore.exceptions.ClientError as err:
            self.logger.error("    ✗ Failed to delete %s: %s", key, err)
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
                self.logger.debug(
                    "    New file: %s (%s)", key, self._format_bytes(size)
                )
                continue
            dest_size, dest_etag = dest_objects[key]
            if dest_size != size:
                to_copy.append((key, size))
                total_copy_bytes += size
                self.logger.debug(
                    "    Changed: %s (src:%s != dst:%s)",
                    key,
                    self._format_bytes(size),
                    self._format_bytes(dest_size),
                )
            elif self.compare == "etag" and dest_etag != etag:
                to_copy.append((key, size))
                total_copy_bytes += size
                self.logger.debug(
                    "    Changed: %s (ETag src:%s != dst:%s)", key, etag, dest_etag
                )

        if self.delete_extraneous:
            extra = set(dest_objects.keys()) - set(src_objects.keys())
            if extra:
                to_delete = extra
                self.logger.debug("  Files to delete: %d", len(to_delete))
                for k in list(to_delete)[:5]:
                    self.logger.debug("    - %s", k)
                if len(to_delete) > 5:
                    self.logger.debug("    ... and %d more", len(to_delete) - 5)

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

        self.logger.debug("  Starting parallel copy (%d workers)...", self.max_workers)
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
                    self.logger.debug(
                        "  Progress: %d/%d (%.0f%%) - %d ok, %d failed",
                        completed,
                        len(to_copy),
                        completed / len(to_copy) * 100,
                        success,
                        failed,
                    )

        copy_duration = time.time() - copy_start
        throughput = total_copy_bytes / copy_duration if copy_duration > 0 else 0.0
        self.logger.info(
            "  ✓ Copied %d objects in %.1fs (%s/s)",
            success,
            copy_duration,
            self._format_bytes(int(throughput)),
        )
        if unverified > 0:
            self.logger.warning(
                "  ⚠ %d copies not verified against the source", unverified
            )
        if failed > 0:
            self.logger.warning("  ⚠ %d objects failed to copy", failed)

        return success, failed

    def sync_bucket(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self, bucket_name: str, bucket_num: int, total_buckets: int
    ) -> None:
        """Synchronize single bucket from source to destination."""
        self.logger.info("")
        self.logger.info("=" * 70)
        self.logger.info("[%d/%d]: %s", bucket_num, total_buckets, bucket_name)
        self.logger.info("=" * 70)

        bucket_start = time.time()

        self.logger.debug("  Checking if bucket exists on destination...")
        exists = self.bucket_exists(bucket_name)
        if exists is None:
            self.logger.warning("  Skipping bucket due to HeadBucket failure")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return
        if exists:
            self.logger.debug("  Bucket already exists on destination")
        elif not self.create_bucket(bucket_name):
            self.logger.warning("  Skipping bucket due to creation failure")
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
            self.logger.warning("  Skipping bucket due to listing failure")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return

        self.logger.info("  Source: %d objects", len(src_objects))
        self.logger.info("  Destination: %d objects", len(dest_objects))

        # Calculate differences
        self.logger.debug("  Calculating differences...")
        to_copy, to_delete, total_copy_bytes = self._calculate_differences(
            src_objects, dest_objects
        )

        if not to_copy and not to_delete:
            self.logger.info("  ✓ Already synchronized (no changes needed)")
            self.stats["buckets_processed"] += 1
            bucket_duration = time.time() - bucket_start
            self.logger.debug("  Bucket processing time: %.1fs", bucket_duration)
            return

        self.logger.info(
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
            self.logger.debug(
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
            self.logger.info(
                "  ✓ Deleted %d objects in %.1fs", success_del, delete_duration
            )
            if failed_del > 0:
                self.logger.warning("  ⚠ %d objects failed to delete", failed_del)

        bucket_duration = time.time() - bucket_start
        self.logger.info("  ✓ Bucket completed in %.1fs", bucket_duration)
        self.logger.debug(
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
        self.logger.error(
            "  ✗ Not deleting %d of the %d objects at the destination: that's over "
            "its %d%% delete limit. Check the source, and if they should go, run "
            "once with --max-delete-percent 100",
            *(len(to_delete), len(dest_objects), limit),
        )
        self.stats["errors"] += 1
        return True

    def mirror_all_buckets(self) -> None:
        """Execute full mirror operation across all buckets."""
        self.logger.debug("=" * 70)
        self.logger.debug("BUCKET DISCOVERY")
        self.logger.debug("=" * 70)

        buckets = self.get_source_buckets()

        if buckets is None:
            return

        if not buckets:
            self.logger.warning("No buckets found to sync")
            return

        self.logger.info("")
        self.logger.info("Starting synchronization of %d bucket(s)", len(buckets))
        self.logger.info(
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
                self.logger.warning("No buckets found to verify")
            return

        self.logger.info("")
        self.logger.info("Verifying %d bucket(s); nothing is written", len(buckets))
        for idx, bucket in enumerate(buckets, 1):
            self.verify_bucket(bucket, idx, len(buckets), check_metadata)

    def verify_bucket(
        self, bucket: str, bucket_num: int, total_buckets: int, check_metadata: bool
    ) -> None:
        """Report what differs between one bucket's source and destination."""
        self.logger.info("")
        self.logger.info("=" * 70)
        self.logger.info("[%d/%d]: %s", bucket_num, total_buckets, bucket)
        self.logger.info("=" * 70)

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
            self.logger.warning("  Skipping bucket: it couldn't be checked in full")
            self.stats["buckets_skipped"] += 1
            self.stats["errors"] += 1
            return

        self.logger.info("  Source: %d objects", len(src))
        if exists:
            self.logger.info("  Destination: %d objects", len(dest))
        else:
            self.logger.warning("  ✗ Bucket missing on the destination")
            self.differences["missing_buckets"] += 1

        common = [key for key in src if key in dest]
        size = self._format_bytes
        found = {
            "missing": [key for key in src if key not in dest],
            "extra": [key for key in dest if key not in src],
            "size": [
                f"{key} (src:{size(src[key][0])} != dst:{size(dest[key][0])})"
                for key in common
                if src[key][0] != dest[key][0]
            ],
            "etag": [
                f"{key} (src:{src[key][1]} != dst:{dest[key][1]})"
                for key in common
                if self.compare == "etag"
                and src[key][0] == dest[key][0]
                and src[key][1] != dest[key][1]
            ],
            "metadata": (
                self._metadata_differences(bucket, common) if check_metadata else []
            ),
        }
        descriptions = {
            "missing": "missing on the destination",
            "extra": "only on the destination",
            "size": "with a different size",
            "etag": "with a different ETag",
            "metadata": "with different metadata",
        }
        for kind, lines in found.items():
            self.differences[kind] += len(lines)
            self._report_differences(descriptions[kind], sorted(lines))

        if exists and not any(found.values()):
            self.logger.info("  ✓ Destination matches")
        self.stats["buckets_processed"] += 1
        self.stats["objects_checked"] += len(src)

    def _report_differences(self, description: str, lines: List[str]) -> None:
        """Log how many of one kind of difference, the first five, then the rest."""
        if not lines:
            return
        self.logger.warning("  ✗ %d %s", len(lines), description)
        for line in lines[:5]:
            self.logger.warning("    - %s", line)
        if len(lines) > 5:
            self.logger.warning("    ... and %d more", len(lines) - 5)
            for line in lines[5:]:
                self.logger.debug("    - %s", line)

    def _metadata_differences(self, bucket: str, keys: List[str]) -> List[str]:
        """HEAD each key on both sides, returning the keys whose metadata differs."""

        def compare(key: str) -> Optional[str]:
            try:
                src = self.source_client.head_object(Bucket=bucket, Key=key)
                dest = self.dest_client.head_object(Bucket=bucket, Key=key)
            except (
                botocore.exceptions.BotoCoreError,
                botocore.exceptions.ClientError,
            ) as err:
                self.logger.error(
                    "    ✗ Failed to read the metadata of %s: %s", key, err
                )
                with self._stats_lock:
                    self.stats["errors"] += 1
                return None
            differ = metadata_differences(metadata_of(src), metadata_of(dest))
            return f"{key} ({', '.join(differ)})" if differ else None

        self.logger.debug("  Comparing metadata of %d objects...", len(keys))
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

        self.logger.info("")
        self.logger.info("=" * 70)
        self.logger.info("VERIFY SUMMARY")
        self.logger.info("=" * 70)
        duration = time.time() - self.stats["start_time"]
        self.logger.info(
            "Duration: %.1fs (%s)", duration, self._format_duration(duration)
        )
        if result == "MATCH":
            self.logger.info("%s", line)
        else:
            self.logger.error("%s", line)
        self.logger.info("=" * 70)
        return result == "MATCH"

    def print_summary(self) -> None:
        """Generate and log final summary report."""
        duration = time.time() - self.stats["start_time"]

        self.logger.info("")
        self.logger.info("=" * 70)
        self.logger.info("FINAL SUMMARY")
        self.logger.info("=" * 70)
        self.logger.info(
            "Started:  %s",
            datetime.fromtimestamp(self.stats["start_time"]).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        )
        self.logger.info("Finished: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self.logger.info(
            "Duration: %.1fs (%s)", duration, self._format_duration(duration)
        )
        self.logger.info("")
        self.logger.info("Buckets:")
        self.logger.info("  - Processed: %d", self.stats["buckets_processed"])
        self.logger.info("  - Created:   %d", self.stats["buckets_created"])
        if self.stats["buckets_skipped"] > 0:
            self.logger.info("  - Skipped:   %d", self.stats["buckets_skipped"])
        self.logger.info("")
        self.logger.info("Objects:")
        self.logger.info("  - Copied:    %d", self.stats["objects_copied"])
        if self.stats["objects_unverified"] > 0:
            self.logger.warning(
                "    ⚠ %d of them not verified against the source",
                self.stats["objects_unverified"],
            )
        self.logger.info("  - Deleted:   %d", self.stats["objects_deleted"])
        self.logger.info("")
        self.logger.info(
            "Data transferred: %s",
            self._format_bytes(self.stats["bytes_transferred"]),
        )

        if duration > 0 and self.stats["bytes_transferred"] > 0:
            throughput = self.stats["bytes_transferred"] / duration
            self.logger.info(
                "Average throughput: %s/s",
                self._format_bytes(int(throughput)),
            )

        self.logger.info("")
        if self.stats["errors"] > 0:
            self.logger.warning("⚠ Errors encountered: %d", self.stats["errors"])
            self.logger.info("Status: COMPLETED WITH ERRORS")
        else:
            self.logger.info("✓ Status: COMPLETED SUCCESSFULLY")

        self.logger.info("=" * 70)


def setup_logging(args: argparse.Namespace) -> logging.Logger:
    """Configure logging with appropriate handlers and formatters."""
    logger = logging.getLogger("s3mirror")
    logger.setLevel(logging.DEBUG)

    logger.handlers.clear()

    if args.log_file and not args.debug:
        console_level = logging.ERROR
    elif args.quiet:
        console_level = logging.ERROR
    elif args.debug:
        console_level = logging.DEBUG
    else:
        console_level = logging.INFO

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(console_level)

    if args.debug:
        console_format = ColoredFormatter("[%(levelname)s] %(message)s")
    else:
        console_format = logging.Formatter("%(message)s")

    console_handler.setFormatter(console_format)
    logger.addHandler(console_handler)

    if args.log_file:
        file_handler = logging.FileHandler(args.log_file, mode="a")
        file_handler.setLevel(logging.DEBUG)
        file_format = logging.Formatter(
            "%(asctime)s [%(levelname)-8s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler.setFormatter(file_format)
        logger.addHandler(file_handler)

        logger.info("")
        logger.info("#" * 70)
        logger.info("# NEW SESSION: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        logger.info("#" * 70)

    return logger


class ConfigError(ValueError):
    """Config values s3mirror won't run with, one problem per line."""

    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("\n".join(self.problems))

    def report(self, path) -> str:
        """The message for standard error: one line, or one line per problem."""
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
    if config_path:
        config = read_config_file(config_path)
    else:
        config = deepcopy(DEFAULT_CONFIG)
    try:
        return validate_config(config, apply_environment(config, environ))
    except ConfigError as err:
        print(err.report(config_path), file=sys.stderr)
        sys.exit(1)


def read_config_file(config_path: str) -> dict:
    """The config file merged over the defaults, exiting 1 if it can't be read."""
    config_file = Path(config_path)

    if not config_file.exists():
        print(f"Error: Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    try:
        with open(config_file, "r", encoding="utf-8") as file:
            config_suffix = config_file.suffix.lower()
            if config_suffix == ".json":
                user_config = json.load(file)
            elif config_suffix in {".yaml", ".yml"}:
                user_config = yaml.safe_load(file)
            else:
                print(
                    "Error: Unsupported config format. Use .yaml, .yml or .json",
                    file=sys.stderr,
                )
                sys.exit(1)

        if user_config is None:
            user_config = {}

        if not isinstance(user_config, dict):
            print(
                "Error: Config file must contain a top-level mapping", file=sys.stderr
            )
            sys.exit(1)

        config = deepcopy(DEFAULT_CONFIG)
        for key, value in user_config.items():
            if isinstance(config.get(key), dict) and isinstance(value, dict):
                config[key].update(value)
            else:
                config[key] = value

    except Exception as err:  # pylint: disable=broad-except
        print(f"Error loading config file: {err}", file=sys.stderr)
        sys.exit(1)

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
  %(prog)s --config /etc/s3mirror.yaml --log-file /var/log/s3mirror.log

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
        help="Log to file (console shows only errors unless --debug specified)",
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


def main():
    """Main application entry point."""
    args = parse_arguments()

    config = apply_flags(load_config(args.config), args)
    verify = args.verify or args.verify_metadata

    if args.show_config:
        print(json.dumps(redacted_config(config), indent=2))
        sys.exit(0)

    logger = setup_logging(args)

    logger.info("=" * 70)
    logger.info("S3 BUCKET MIRROR")
    logger.info("Session started: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    logger.info("=" * 70)

    # urllib3 warns on every request made without certificate checks. Say it once
    # per endpoint instead, and only for one that really has them off: botocore
    # verifies when verify is None, and a CA bundle path verifies too.
    unverified = [
        label
        for label in ("source", "destination")
        if not tls_verified(config[label].get("verify_ssl", True))
    ]
    if unverified:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    for label in unverified:
        logger.warning("⚠ TLS certificate verification is off for the %s", label)

    # SIGTERM, from kill, systemctl stop or docker stop, is handled like Ctrl+C.
    # Without a handler it ends the run mid-transfer, and in a container, where
    # s3mirror is process 1, the kernel ignores it altogether.
    previous = {
        signum: signal.signal(signum, _stop_on_signal)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        mirror = S3Mirror(config, logger)

        if not mirror.verify_connections():
            logger.error("Connection verification failed - aborting")
            sys.exit(1)

        if verify:
            mirror.verify_all_buckets(args.verify_metadata)
            sys.exit(0 if mirror.print_verify_summary(args.verify_metadata) else 1)

        mirror.mirror_all_buckets()
        mirror.print_summary()

        sys.exit(1 if mirror.stats["errors"] > 0 else 0)

    except (StopRequested, KeyboardInterrupt) as stop:
        signum = getattr(stop, "signum", signal.SIGINT)
        if signum == signal.SIGINT:
            logger.warning("\n\nOperation cancelled by user (Ctrl+C)")
        else:
            logger.warning("Operation stopped by %s", signal.Signals(signum).name)
        sys.exit(128 + signum)
    except Exception as err:  # pylint: disable=broad-except
        logger.exception("FATAL ERROR: %s", err)
        sys.exit(1)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    main()
