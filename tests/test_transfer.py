"""Part sizes for multipart uploads, which S3 caps at 10,000 parts."""

import hashlib
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest

import s3mirror

MIB = 1024**2
GIB = 1024**3
TIB = 1024**4
DEFAULT_PART = s3mirror.DEFAULT_CONFIG["performance"]["multipart_chunksize"]


@pytest.mark.parametrize(
    "size",
    [0, 1, 8 * MIB, 10_000 * DEFAULT_PART, 10_000 * DEFAULT_PART + 1, 80 * GIB, TIB],
)
def test_every_object_fits_in_10000_parts(size):
    """Sizes either side of 10,000 default parts (about 78 GiB), and well past it."""
    part = s3mirror.part_size_for(size, DEFAULT_PART)

    assert math.ceil(size / part) <= 10_000
    assert part >= DEFAULT_PART
    assert part % MIB == 0


def test_the_largest_object_stays_within_the_part_size_limit():
    """S3's 5 TiB object limit fits in 10,000 parts of well under 5 GiB."""
    part = s3mirror.part_size_for(5 * TIB, DEFAULT_PART)

    assert math.ceil(5 * TIB / part) <= 10_000
    assert part <= 5 * GIB


def test_the_configured_part_size_is_kept_when_it_fits():
    """Up to about 78 GiB, the default 8 MiB parts are used unchanged."""
    assert s3mirror.part_size_for(10_000 * DEFAULT_PART, DEFAULT_PART) == DEFAULT_PART
    assert s3mirror.part_size_for(GIB, 64 * MIB) == 64 * MIB


def test_the_part_size_stays_within_s3s_limits():
    """S3 rejects parts under 5 MiB (other than the last) and over 5 GiB."""
    assert s3mirror.part_size_for(GIB, 1 * MIB) == 5 * MIB
    assert s3mirror.part_size_for(GIB, 6 * GIB) == 5 * GIB


def test_copy_object_uploads_a_large_object_in_larger_parts(
    source, destination, config, monkeypatch
):
    """With checksums off, the part size goes into the upload's TransferConfig.

    The object is tiny, but copy_object sizes the upload from HeadObject's length,
    so reporting 100 GiB there shows the TransferConfig a real one would get.
    """
    source.put("media-assets", {"film.mov": b"frames"})
    destination.put("media-assets", {})
    merged = deepcopy(s3mirror.DEFAULT_CONFIG)
    merged["source"].update(config["source"])
    merged["destination"].update(config["destination"])
    merged["sync"]["verify_checksums"] = False
    mirror = s3mirror.S3Mirror(merged, logging.getLogger("test"))
    uploads = []
    upload = mirror.dest_client.upload_fileobj
    head = mirror.source_client.head_object

    def record(*args, Config, **kwargs):  # pylint: disable=invalid-name
        uploads.append(Config)
        return upload(*args, Config=Config, **kwargs)

    def huge(**kwargs):
        return {**head(**kwargs), "ContentLength": 100 * GIB}

    monkeypatch.setattr(mirror.dest_client, "upload_fileobj", record)
    monkeypatch.setattr(mirror.source_client, "head_object", huge)

    assert mirror.copy_object("media-assets", "film.mov") == s3mirror.UNCHECKED

    assert len(uploads) == 1
    assert math.ceil(100 * GIB / uploads[0].multipart_chunksize) <= 10_000
    assert destination.objects("media-assets") == {"film.mov": b"frames"}


@pytest.mark.parametrize(
    "size, parts, expected",
    [
        (25 * GIB, 50, 512 * MIB),
        (25 * GIB - 3, 50, 512 * MIB),
        (130 * MIB, 3, 64 * MIB),
        (100 * MIB, 2, 64 * MIB),
        (40 * MIB + 1, 3, 16 * MIB),
        (23 * MIB, 5, 5 * MIB),
        (12 * MIB, 3, 5 * MIB),
        (21 * MIB, 3, 8 * MIB),
        (7 * MIB, 1, 7 * MIB),
        (0, 1, 0),
    ],
    ids=[
        "512MiB-parts",
        "512MiB-parts-short-last",
        "64MiB-parts",
        "64MiB-two-parts",
        "16MiB-parts",
        "5MiB-parts",
        "never-under-5MiB",
        "power-of-two-first",
        "one-part",
        "empty-one-part",
    ],
)
def test_the_source_part_size_is_worked_out_from_size_and_count(size, parts, expected):
    """A wrong part size gives a different multipart ETag, so the copy can't be verified.

    12 MiB in three parts fits 4 MiB parts as well as 5 MiB ones, but S3 refuses
    parts under 5 MiB, so it can only have been 5.
    """
    assert s3mirror.source_part_size(size, parts) == expected


@pytest.mark.parametrize(
    "size, parts",
    [(6 * GIB, 1), (10 * MIB, 3), (2 * MIB, 2)],
    ids=["one-part-over-5GiB", "parts-under-5MiB", "two-tiny-parts"],
)
def test_no_part_size_is_given_when_none_could_have_been_used(size, parts):
    """S3 caps a part at 5 GiB, and only the last may be under 5 MiB."""
    assert s3mirror.source_part_size(size, parts) is None


class ReadOnlyBody:  # pylint: disable=too-few-public-methods
    """A source body with read() and nothing else, as older botocore's StreamingBody is."""

    def __init__(self, data: bytes, piece: int):
        self._data = data
        self._piece = piece

    def read(self, amt=None):
        """Return up to amt bytes, and never more than one piece."""
        amt = self._piece if amt is None else min(amt, self._piece)
        chunk, self._data = self._data[:amt], self._data[amt:]
        return chunk


def test_a_part_is_streamed_from_a_body_that_has_only_read():
    """Debian 13's botocore 1.37 has no readinto(), which broke every multipart copy.

    The part comes through whole from uneven reads, with its MD5, and the next part's
    bytes are left. A body that ends early fails the part.
    """
    data = bytes(range(256)) * 9000
    body = ReadOnlyBody(data + b"next part", piece=4097)
    reader = s3mirror.HashingReader(body, len(data))

    assert b"".join(iter(lambda: reader.read(65536), b"")) == data
    assert reader.md5.hexdigest() == hashlib.md5(data).hexdigest()
    assert body.read(9) == b"next part"
    short = s3mirror.HashingReader(ReadOnlyBody(b"abc", piece=2), 5)
    with pytest.raises(s3mirror.CopyCheckFailed, match="ended 2 bytes early"):
        for _ in range(3):
            short.read(4)


def test_only_a_few_calls_per_worker_wait_in_the_pool():
    """A bucket's copies go to the pool a few at a time, not all at once.

    Queueing all 630,000 of a Mailcow vmail bucket's copies up front took 1.3 GB.
    """
    merged = deepcopy(s3mirror.DEFAULT_CONFIG)
    merged["performance"]["max_workers"] = 2
    mirror = s3mirror.S3Mirror(merged, logging.getLogger("test"))
    lock = threading.Lock()
    waiting = {"now": 0, "most": 0}

    def work(item):
        with lock:
            waiting["now"] -= 1
        return item * 2

    class CountingPool(ThreadPoolExecutor):
        """Counts the calls handed to the pool and not yet started."""

        def submit(self, fn, /, *args, **kwargs):
            with lock:
                waiting["now"] += 1
                waiting["most"] = max(waiting["most"], waiting["now"])
            return super().submit(fn, *args, **kwargs)

    with CountingPool(max_workers=2) as pool:
        # pylint: disable-next=protected-access
        results = list(mirror._each_result(pool, work, range(5000)))

    assert sorted(results) == [item * 2 for item in range(5000)]
    assert waiting["most"] <= 2 * 4
