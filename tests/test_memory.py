"""Memory use doesn't grow with the number of objects in a bucket."""

import tracemalloc
from copy import deepcopy

import pytest

import s3mirror


class Listed:
    """A stand-in for one side's client, whose bucket holds `count` objects, made up a
    page at a time as a real listing would arrive."""

    def __init__(self, count: int):
        self.count = count

    def head_bucket(self, **_):
        """The bucket is always there."""
        return {}

    def get_paginator(self, _name):
        """It is its own ListObjectsV2 paginator."""
        return self

    def paginate(self, **_):
        """Yield the listing's pages of 1,000 objects."""
        for first in range(0, self.count, 1000):
            last = min(first + 1000, self.count)
            yield {
                "Contents": [
                    {
                        "Key": f"blocks/objects/{n:040x}",
                        "Size": 4096 + n,
                        "ETag": f'"{n:032x}"',
                    }
                    for n in range(first, last)
                ]
            }


# What each side holds, as a multiple of the count, and whether the run verifies.
SHAPES = {
    "first-copy": (1, 0, False),
    "in-sync": (1, 1, False),
    "verify-against-empty": (1, 0, True),
}


def peak(shape: str, count: int, monkeypatch) -> int:
    """The most memory one bucket's run allocated, checking it did what it should."""
    src, dest, verify = SHAPES[shape]
    mirror = s3mirror.S3Mirror(deepcopy(s3mirror.DEFAULT_CONFIG))
    mirror.source_client = Listed(count * src)
    mirror.dest_client = Listed(count * dest)
    monkeypatch.setattr(mirror, "copy_object", lambda bucket, key: s3mirror.VERIFIED)
    tracemalloc.start()
    try:
        if verify:
            mirror.verify_bucket("seafile", check_metadata=False)
        else:
            mirror.sync_bucket("seafile")
        most = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    copies = count if shape == "first-copy" else 0
    assert mirror.stats["objects_copied"] == copies
    assert mirror.differences["missing"] == (count if verify else 0)
    assert not mirror.stats["errors"] or verify
    return most


@pytest.mark.parametrize("shape", SHAPES)
def test_memory_stays_flat_however_many_objects_a_bucket_holds(shape, monkeypatch):
    """Holding a listing of Seafile's 2.8 million objects, or a first copy's list of
    them all, took the off-site mirror past its 1 GB limit."""
    small, large = (peak(shape, count, monkeypatch) for count in (25_000, 100_000))

    assert large < small * 1.5, f"{small} bytes for 25,000 objects, {large} for 100,000"
