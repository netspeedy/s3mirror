"""Copies that keep the source's ETag and metadata, run against the moto servers."""

# pytest passes fixtures as arguments, so a test that needs several takes several.
# pylint: disable=too-many-arguments,too-many-positional-arguments

from datetime import datetime, timezone

import pytest

from tests.conftest import endpoint_config, logged

MIB = 1024**2

METADATA = {
    "ContentType": "application/json",
    "ContentEncoding": "gzip",
    "ContentDisposition": 'attachment; filename="state.json"',
    "ContentLanguage": "en-GB",
    "CacheControl": "max-age=60",
    "Expires": datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    "WebsiteRedirectLocation": "/elsewhere",
    "Metadata": {"backup-format": "v3", "chunk": "ab12"},
}


def head_metadata(endpoint, bucket, key) -> dict:
    """The metadata s3mirror copies, as HeadObject reports it."""
    head = endpoint.client.head_object(Bucket=bucket, Key=key)
    return {name: head.get(name) for name in METADATA}


def test_copies_keep_the_source_etag_and_metadata(source, destination, config, run):
    """A plain PUT and multipart uploads of one and several parts all keep their ETag.

    The backup tool reads its user metadata back on restore, so losing it would only
    show up when a restore from the copy fails.
    """
    source.put("backups", {"state.json": b'{"n": 1}', "empty": b""}, **METADATA)
    source.put_multipart(
        "backups", "chunks/ab/ab12", [b"a" * 5 * MIB, b"b" * 5 * MIB, b"c"], **METADATA
    )
    source.put_multipart("backups", "one-part.bin", [b"d" * 1000])

    code, output = run(config)

    assert code == 0, output
    assert destination.etags("backups") == source.etags("backups")
    assert destination.objects("backups") == source.objects("backups")
    for key in ("state.json", "empty", "chunks/ab/ab12"):
        assert head_metadata(destination, "backups", key) == METADATA
    assert not logged(output, "Copy not verified")


def test_copies_to_an_https_destination_keep_the_etag(source, tls_source, run):
    """The destination's bodies go unsigned over HTTPS too, parts included.

    Signing a body means reading it twice, and a streamed one can't be rewound.
    """
    source.put("backups", {"state.json": b'{"n": 1}'})
    source.put_multipart("backups", "chunks/ab/ab12", [b"a" * 5 * MIB, b"b"])
    config = {
        "source": endpoint_config(source, "SOURCE"),
        "destination": {
            **endpoint_config(tls_source, "DEST"),
            "verify_ssl": tls_source.ca,
        },
    }

    code, output = run(config)

    assert code == 0, output
    assert tls_source.etags("backups") == source.etags("backups")
    assert tls_source.objects("backups") == source.objects("backups")


@pytest.mark.parametrize(
    "compare, copied", [("etag", True), ("size", False)], ids=["etag", "size"]
)
def test_a_same_size_rewrite_is_copied_when_comparing_etags(
    source, destination, config, run, compare, copied
):
    """A rewritten InRelease is the same length but different content."""
    source.put("apt", {"dists/stable/InRelease": b"version 1.0.1"})
    destination.put("apt", {"dists/stable/InRelease": b"version 1.0.0"})
    config["sync"] = {"compare": compare}

    code, output = run(config)

    assert code == 0, output
    expected = b"version 1.0.1" if copied else b"version 1.0.0"
    assert destination.objects("apt") == {"dists/stable/InRelease": expected}


def test_a_copy_whose_part_size_cant_be_worked_out_is_kept_and_reported(
    source, destination, config, run
):
    """10 MiB in two 5 MiB parts also fits 8 MiB parts, and powers of two win.

    The copy is complete and correct, but its ETag differs from the source's, so it
    can't be verified against it, and the run says so without failing.
    """
    source.put_multipart("media", "film.mov", [b"a" * 5 * MIB, b"b" * 5 * MIB])

    code, output = run(config)

    assert code == 0, output
    assert destination.objects("media") == source.objects("media")
    assert destination.etags("media") != source.etags("media")
    assert logged(output, "Copy not verified", key="film.mov", level="WARN")
    assert logged(output, "Run finished", result="success", unverified="1")


def test_metadata_is_kept_with_checksums_off(source, destination, config, run):
    """verify_checksums: false copies the old way, but still keeps the metadata."""
    source.put("backups", {"state.json": b'{"n": 1}'}, **METADATA)
    config["sync"] = {"verify_checksums": False}

    code, output = run(config)

    assert code == 0, output
    assert destination.objects("backups") == source.objects("backups")
    assert head_metadata(destination, "backups", "state.json") == METADATA


def test_a_failed_upload_is_retried_from_the_source(
    source, destination, config, run, faults
):
    """botocore can't rewind a streamed body, so s3mirror opens the source again."""
    source.put("media", {"state.json": b'{"n": 1}'})
    faults.fail("DESTINATION", "PutObject", times=1, code="InternalError", status=500)

    code, output = run(config)

    assert code == 0, output
    assert logged(output, "Copy retry", key="state.json", attempt="2", level="WARN")
    assert destination.objects("media") == source.objects("media")
    assert destination.etags("media") == source.etags("media")


def test_a_small_object_is_sent_again_without_reading_the_source_again(
    source, destination, config, run, faults
):
    """botocore resends a small object's PUT itself after a dropped connection.

    A streamed body can't be rewound, so each drop used to fail the attempt, and a
    file that met three in a row wasn't copied.
    """
    source.put("media", {"state.json": b'{"n": 1}'})
    faults.drop("DESTINATION", "PutObject", times=1)
    reads = []
    faults.tamper("SOURCE", "GetObject", reads.append)

    code, output = run(config)

    assert code == 0, output
    assert not logged(output, "Copy retry")
    assert len(reads) == 1
    assert destination.objects("media") == source.objects("media")
    assert destination.etags("media") == source.etags("media")


def test_a_failed_part_is_sent_again_without_starting_the_object_again(
    source, destination, config, run, faults
):
    """A dropped connection on a big object's last part shouldn't cost the others."""
    source.put_multipart("media", "film.mov", [b"a" * 5 * MIB, b"b" * 5 * MIB, b"c"])
    faults.fail(
        "DESTINATION", "UploadPart", after=1, times=1, code="InternalError", status=500
    )
    started = []
    faults.tamper("DESTINATION", "CreateMultipartUpload", started.append)

    code, output = run(config)

    assert code == 0, output
    assert logged(output, "Part retry", key="film.mov", part="2")
    assert len(started) == 1
    assert destination.objects("media") == source.objects("media")
    assert destination.etags("media") == source.etags("media")
    uploads = destination.client.list_multipart_uploads(Bucket="media")
    assert not uploads.get("Uploads")


def test_a_destination_that_doesnt_keep_the_etag_fails_the_copy(
    source, config, run, faults
):
    """A store whose ETags aren't MD5s, such as AWS with SSE-KMS, can't be verified."""
    source.put("media", {"logo.svg": b"<svg/>"})

    def other_etag(parsed):
        parsed["ETag"] = '"00000000000000000000000000000000"'

    faults.tamper("DESTINATION", "PutObject", other_etag)

    code, output = run(config)

    assert code == 1, output
    failed = logged(output, "Copy failed", key="logo.svg", level="ERROR")
    assert failed and failed[0]["error"].startswith("the destination's ETag is 0000")
    assert "sync.verify_checksums to false" in failed[0]["hint"]
