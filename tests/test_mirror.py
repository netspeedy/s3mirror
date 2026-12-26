"""Mirroring tests, run against two moto S3 servers from conftest.py."""

# pytest passes fixtures as arguments, so a test that needs several takes several.
# pylint: disable=too-many-arguments,too-many-positional-arguments

import pytest
from botocore.exceptions import ReadTimeoutError

from tests.conftest import logged

IN_SYNC = {f"exports/2026-11-0{n}.csv": f"export {n}".encode() for n in range(1, 6)}


def test_a_run_copies_new_and_changed_objects_and_deletes_the_rest(
    source, destination, config, run
):
    """The baseline: what the failure tests below expect when nothing fails."""
    source.put("app-data", {"new.txt": b"new", "changed.txt": b"longer now", **IN_SYNC})
    destination.put("app-data", {"changed.txt": b"short", "stray.txt": b"x", **IN_SYNC})
    source.put("media-assets", {"logo.svg": b"<svg/>"})

    code, output = run(config)

    assert code == 0, output
    assert destination.buckets() == ["app-data", "media-assets"]
    assert destination.objects("app-data") == source.objects("app-data")
    assert destination.objects("media-assets") == {"logo.svg": b"<svg/>"}


@pytest.mark.parametrize("after", [0, 1], ids=["first-page", "second-page"])
@pytest.mark.parametrize("side", ["SOURCE", "DESTINATION"])
def test_a_failed_listing_skips_the_bucket_and_deletes_nothing(
    source, destination, config, run, faults, side, after
):
    """A listing that doesn't finish leaves the bucket alone and fails the run.

    With two keys a page, a failure on the second page means the first two keys were
    listed and the rest weren't, which used to make the rest look extraneous.
    """
    source.put("app-data", {"new.txt": b"new", **IN_SYNC})
    destination.put("app-data", {"stray.txt": b"x", **IN_SYNC})
    source.put("media-assets", {"logo.svg": b"<svg/>"})
    before = destination.objects("app-data")
    faults.page_size(side, 2)
    faults.fail(side, "ListObjectsV2", bucket="app-data", after=after)

    code, output = run(config)

    assert code == 1, output
    assert destination.objects("app-data") == before
    assert logged(output, "Listing failed", bucket="app-data", side=side.lower())
    assert logged(output, "Bucket finished", bucket="app-data", result="failed")
    # The other bucket is still mirrored.
    assert destination.objects("media-assets") == {"logo.svg": b"<svg/>"}


def test_a_listing_that_times_out_skips_only_that_bucket(
    source, destination, config, run, faults
):
    """A timeout partway through a listing skips that bucket rather than the run."""
    source.put("app-data", IN_SYNC)
    destination.put("app-data", {"stray.txt": b"x", **IN_SYNC})
    source.put("media-assets", {"logo.svg": b"<svg/>"})
    before = destination.objects("app-data")
    faults.page_size("SOURCE", 2)
    faults.fail(
        "SOURCE",
        "ListObjectsV2",
        bucket="app-data",
        after=1,
        raises=ReadTimeoutError(endpoint_url=source.url),
    )

    code, output = run(config)

    assert code == 1, output
    assert destination.objects("app-data") == before
    assert logged(output, "Bucket finished", bucket="app-data", result="failed")
    assert destination.objects("media-assets") == {"logo.svg": b"<svg/>"}


def test_a_failed_bucket_listing_fails_the_run(
    source, destination, config, run, faults
):
    """Listing the source's buckets again after the connection check can fail too."""
    source.put("app-data", IN_SYNC)
    faults.fail("SOURCE", "ListBuckets", after=1)

    code, output = run(config)

    assert code == 1, output
    assert logged(output, "Listing buckets failed", side="source")
    assert not logged(output, "No buckets to mirror")
    assert not destination.buckets()


def test_a_forbidden_head_bucket_skips_the_bucket_without_creating_it(
    source, destination, config, run, faults
):
    """A 403 from HeadBucket says nothing about whether the bucket exists."""
    source.put("app-data", IN_SYNC)
    source.put("media-assets", {"logo.svg": b"<svg/>"})
    faults.fail("DESTINATION", "HeadBucket", bucket="app-data", code="403", status=403)
    faults.fail("DESTINATION", "CreateBucket", bucket="app-data", code="Unexpected")

    code, output = run(config)

    assert code == 1, output
    assert logged(output, "Bucket check failed", bucket="app-data", status_code="403")
    assert logged(output, "Bucket finished", bucket="app-data", result="failed")
    assert not logged(output, "Bucket create failed")
    assert destination.buckets() == ["media-assets"]


def test_a_missing_bucket_reported_as_no_such_bucket_is_created(
    source, destination, config, run, faults
):
    """Some services answer HeadBucket with a NoSuchBucket code, which is a 404 too."""
    source.put("app-data", IN_SYNC)
    faults.fail("DESTINATION", "HeadBucket", code="NoSuchBucket", status=404)

    code, output = run(config)

    assert code == 0, output
    assert logged(output, "Bucket created", bucket="app-data")
    assert destination.objects("app-data") == IN_SYNC


def test_a_bucket_is_created_in_the_destination_region(
    source, destination, config, run
):
    """Outside us-east-1, CreateBucket has to name the region it's sent to."""
    source.put("app-data", IN_SYNC)
    config["destination"]["region_name"] = "eu-west-2"

    code, output = run(config)

    assert code == 0, output
    assert logged(output, "Bucket created", bucket="app-data", region="eu-west-2")
    location = destination.client.get_bucket_location(Bucket="app-data")
    assert location["LocationConstraint"] == "eu-west-2"
    assert destination.objects("app-data") == IN_SYNC


def test_deletes_over_the_limit_are_held_back_and_fail_the_run(
    source, destination, config, run
):
    """A source bucket emptied by mistake mustn't empty the copy once a limit is set."""
    destination.put("backups", {f"day{n}.tar": b"old" for n in range(4)})
    source.put("backups", {"day3.tar": b"old", "day4.tar": b"new"})
    config.setdefault("sync", {})["max_delete_percent"] = 50

    code, output = run(config)

    assert code == 1, output
    held = logged(output, "Deletes held back", bucket="backups", limit="50%")
    assert held and held[0]["deletes"] == "3" and held[0]["objects"] == "4"
    assert held[0]["level"] == "ERROR"
    assert sorted(destination.objects("backups")) == [f"day{n}.tar" for n in range(5)]


@pytest.mark.parametrize(
    "limits, flags",
    [
        ({"max_delete_percent": 75}, ()),
        (
            {
                "max_delete_percent": 10,
                "max_delete_percent_by_bucket": {"backups": None},
            },
            (),
        ),
        ({"max_delete_percent": 10}, ("--max-delete-percent", "100")),
    ],
    ids=["within-the-limit", "bucket-has-no-limit", "flag-allows-it-once"],
)
def test_deletes_within_the_limit_go_ahead(
    source, destination, config, run, limits, flags
):
    """75% of four objects is three, so the same deletes pass a limit of 75."""
    destination.put("backups", {f"day{n}.tar": b"old" for n in range(4)})
    source.put("backups", {"day3.tar": b"old"})
    config.setdefault("sync", {}).update(limits)

    code, output = run(config, *flags)

    assert code == 0, output
    assert destination.objects("backups") == {"day3.tar": b"old"}


# Keys whose UTF-8 binary order differs from a case-folded order, from walking a
# folder tree ('.' and '-' sort before '/'), or from UTF-16's (U+E000 against U+1F600).
SHARED = ["Backups/Linux/VPN/etc.tar.gz", "a b", "a/b", "icons/nagios.png", "z"]
CHANGED = ["B/x", "a.b", "icons/nagios/3com.gif"]
ONLY_SOURCE = ["0", "A.txt", "a-b", "caf\u00e9", "\ue000"]
ONLY_DESTINATION = ["9", "Backups/Linux/boxee.deb", "a_b", "\U0001f600 smile"]


def test_both_listings_are_walked_together_a_page_at_a_time(
    source, destination, config, run, faults
):
    """Keys interleave across pages of different sizes on each side, and every copy
    and delete still lands on the right key."""
    source.put("app-data", {key: b"same" for key in SHARED})
    source.put("app-data", {key: b"new" for key in CHANGED + ONLY_SOURCE})
    destination.put("app-data", {key: b"same" for key in SHARED})
    destination.put("app-data", {key: b"old" for key in CHANGED + ONLY_DESTINATION})
    faults.page_size("SOURCE", 2)
    faults.page_size("DESTINATION", 3)

    code, output = run(config)

    assert code == 0, output
    assert destination.objects("app-data") == source.objects("app-data")
    assert logged(output, "Run finished", copied="8", deleted="4")
    code, output = run(config, "--verify")
    assert code == 0, output


@pytest.mark.parametrize("side", ["SOURCE", "DESTINATION"])
def test_a_listing_out_of_order_fails_the_bucket_and_deletes_nothing(
    source, destination, config, run, faults, side
):
    """Walking both listings together needs each in key order, so one that isn't
    counts as a failed listing."""
    source.put("app-data", IN_SYNC)
    destination.put("app-data", {"stray.txt": b"x", **IN_SYNC})
    before = destination.objects("app-data")
    faults.tamper(side, "ListObjectsV2", lambda parsed: parsed["Contents"].reverse())

    code, output = run(config)

    assert code == 1, output
    assert logged(
        output, "Listing failed", side=side.lower(), error="keys out of order"
    )
    assert logged(output, "Bucket finished", bucket="app-data", result="failed")
    assert destination.objects("app-data") == before


@pytest.mark.parametrize(
    "side, copied",
    [("SOURCE", ["a.txt", "b.txt"]), ("DESTINATION", ["a.txt", "b.txt", "c.txt"])],
)
def test_a_listing_that_fails_partway_keeps_its_copies_and_deletes_nothing(
    source, destination, config, run, faults, side, copied
):
    """Copies start as the listings are walked, so those made before the failure stay,
    but nothing is deleted without two complete listings."""
    source.put("app-data", {key: b"new" for key in ["a.txt", "b.txt", "c.txt"]})
    source.put("app-data", {key: b"new" for key in ["e.txt", "g.txt"]})
    destination.put("app-data", {key: b"x" for key in ["b0.txt", "d.txt", "f.txt"]})
    before = destination.objects("app-data")
    faults.page_size(side, 2)
    faults.fail(side, "ListObjectsV2", bucket="app-data", after=1)

    code, output = run(config)

    assert code == 1, output
    assert logged(output, "Listing failed", side=side.lower(), listed="2")
    assert destination.objects("app-data") == before | dict.fromkeys(copied, b"new")


def test_deletes_are_counted_against_the_whole_destination_listing(
    source, destination, config, run, faults
):
    """The limit compares every delete with every destination object, across pages,
    once the copies are done."""
    destination.put("backups", {f"day{n}.tar": b"old" for n in range(8)})
    source.put("backups", {f"day{n}.tar": b"old" for n in range(3, 8)})
    source.put("backups", {"day8.tar": b"new", "day9.tar": b"new"})
    faults.page_size("SOURCE", 2)
    faults.page_size("DESTINATION", 2)
    config.setdefault("sync", {})["max_delete_percent"] = 25

    code, output = run(config)

    assert code == 1, output
    held = logged(output, "Deletes held back", bucket="backups")
    assert held and held[0]["deletes"] == "3" and held[0]["objects"] == "8"
    assert sorted(destination.objects("backups")) == [f"day{n}.tar" for n in range(10)]

    code, output = run(config, "--max-delete-percent", "40")

    assert code == 0, output
    assert destination.objects("backups") == source.objects("backups")
