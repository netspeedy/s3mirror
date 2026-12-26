"""--verify and --verify-metadata, which compare both sides and write nothing."""

# pytest passes fixtures as arguments, so a test that needs several takes several.
# pylint: disable=too-many-arguments,too-many-positional-arguments

from tests.conftest import logged

MIB = 1024**2
OBJECTS = {
    "objects/ab/ab" + "0" * 62: b"chunk",
    "test-restores/app/2026-12-14T060000Z_passed_2026-12-13T213000Z": b"",
    "dists/stable/InRelease": b"version 1.0.1",
    "state.json": b'{"n": 1}',
}


def mirrored(source, config, run) -> None:
    """Fill the source, mirror it, and check the mirror ran cleanly."""
    source.put("backups", OBJECTS, Metadata={"backup-format": "v3"})
    source.put_multipart("backups", "big.bin", [b"a" * 5 * MIB, b"b"])
    code, output = run(config)
    assert code == 0, output


def test_verify_passes_after_a_mirror(source, config, run):
    """Every key, size, ETag and piece of metadata matches."""
    mirrored(source, config, run)

    code, output = run(config, "--verify-metadata")

    assert code == 0, output
    assert logged(
        output,
        "Run finished",
        result="success",
        buckets="1",
        failed="0",
        objects="5",
        missing_buckets="0",
        missing="0",
        extra="0",
        size_differs="0",
        etag_differs="0",
        metadata_differs="0",
    )


def test_verify_reports_each_difference_and_writes_nothing(
    source, destination, config, run
):
    """One of each kind of difference, and the destination is left exactly as it was."""
    mirrored(source, config, run)
    dest = destination.client
    dest.delete_object(Bucket="backups", Key="state.json")
    dest.put_object(Bucket="backups", Key="stray.txt", Body=b"x")
    dest.put_object(
        Bucket="backups", Key="dists/stable/InRelease", Body=b"version 1.0.0"
    )
    dest.put_object(Bucket="backups", Key="big.bin", Body=b"short")
    before = destination.objects("backups")

    code, output = run(config, "--verify")

    assert code == 1, output
    finished = logged(
        output,
        "Run finished",
        result="failed",
        objects="5",
        missing="1",
        extra="1",
        size_differs="1",
        etag_differs="1",
    )
    assert finished and "metadata_differs" not in finished[0]
    for key, kind in [
        ("state.json", "missing"),
        ("stray.txt", "extra"),
        ("big.bin", "size"),
        ("dists/stable/InRelease", "etag"),
    ]:
        assert logged(output, "Object differs", key=key, difference=kind), key
    assert logged(output, "Bucket differs", bucket="backups", level="ERROR")
    assert destination.objects("backups") == before


def test_verify_metadata_finds_a_header_that_differs(source, destination, config, run):
    """Metadata can differ when keys, sizes and ETags all match."""
    mirrored(source, config, run)
    destination.client.copy_object(
        Bucket="backups",
        Key="state.json",
        CopySource={"Bucket": "backups", "Key": "state.json"},
        Metadata={"backup-format": "v2"},
        ContentType="text/plain",
        MetadataDirective="REPLACE",
    )

    code, output = run(config, "--verify")
    assert code == 0, output

    code, output = run(config, "--verify-metadata")

    assert code == 1, output
    assert logged(output, "Run finished", metadata_differs="1")
    assert logged(
        output,
        "Object differs",
        key="state.json",
        difference="metadata",
        headers="Content-Type,x-amz-meta-backup-format",
    )


def test_verify_doesnt_create_a_missing_bucket(source, destination, config, run):
    """A bucket the destination lacks is a difference, never something to fix."""
    source.put("backups", OBJECTS)

    code, output = run(config, "--verify")

    assert code == 1, output
    assert logged(output, "Bucket missing", bucket="backups", side="destination")
    assert logged(output, "Run finished", missing_buckets="1", missing="4")
    assert not destination.buckets()


def test_verify_compares_sizes_only_when_told_to(source, destination, config, run):
    """compare: size leaves ETags out of the verdict, as it does out of copying."""
    source.put("apt", {"dists/stable/InRelease": b"version 1.0.1"})
    destination.put("apt", {"dists/stable/InRelease": b"version 1.0.0"})
    config["sync"] = {"compare": "size"}

    code, output = run(config, "--verify")

    assert code == 0, output
    finished = logged(output, "Run finished", result="success")
    assert finished and "etag_differs" not in finished[0]


def test_a_failed_listing_makes_the_verdict_incomplete(source, config, run, faults):
    """A bucket that couldn't be listed in full was never compared, so it can't match."""
    mirrored(source, config, run)
    faults.fail("DESTINATION", "ListObjectsV2")

    code, output = run(config, "--verify")

    assert code == 1, output
    assert logged(output, "Listing failed", bucket="backups", side="destination")
    assert logged(output, "Run finished", result="failed", buckets="1", failed="1")


def test_verify_logs_the_first_five_of_each_difference_as_warnings(
    source, destination, config, run_streams, faults
):
    """Differences are reported as both listings are walked, a page at a time."""
    source.put("backups", {f"day{n}.tar": b"x" for n in range(7)})
    destination.put("backups", {"stray.tar": b"x"})
    faults.page_size("SOURCE", 2)

    code, out, err = run_streams(config, "--verify", "--debug")

    assert code == 1, out + err
    warned = logged(err, "Object differs", difference="missing", level="WARN")
    debug = logged(out, "Object differs", difference="missing", level="DEBUG")
    assert [line["key"] for line in warned] == [f"day{n}.tar" for n in range(5)]
    assert [line["key"] for line in debug] == ["day5.tar", "day6.tar"]
    assert logged(err, "Bucket differs", missing="7", extra="1")
