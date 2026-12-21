"""Choosing buckets, and taking endpoints and keys from the environment."""

# pytest passes fixtures as arguments, so a test that needs several takes several.
# pylint: disable=too-many-arguments,too-many-positional-arguments

import pytest

from tests.conftest import logged, run_started

OBJECTS = {"exports/2026-11-01.csv": b"export 1"}
AWS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


def test_bucket_flags_mirror_only_those_buckets(source, destination, config, run):
    """--bucket replaces include_buckets for the run."""
    for bucket in ("app-data", "media-assets", "scratch"):
        source.put(bucket, OBJECTS)
    config["sync"] = {"include_buckets": ["scratch"]}

    code, output = run(config, "--bucket", "app-data", "--bucket", "media-assets")

    assert code == 0, output
    assert destination.buckets() == ["app-data", "media-assets"]


def test_named_buckets_never_list_buckets(source, destination, config, run, faults):
    """A key scoped to one bucket usually can't call ListBuckets on either side."""
    source.put("app-data", OBJECTS)
    faults.fail("SOURCE", "ListBuckets")
    faults.fail("DESTINATION", "ListBuckets")

    code, output = run(config, "--bucket", "app-data")

    assert code == 0, output
    assert logged(output, "Source connected", named="1")
    assert logged(output, "Destination connected", named="1", present="0")
    assert destination.objects("app-data") == OBJECTS


def test_a_named_bucket_missing_on_the_source_stops_the_run(
    source, destination, config, run
):
    """A misspelt name is an error before anything is written, not a skipped bucket."""
    source.put("app-data", OBJECTS)

    code, output = run(config, "--bucket", "app-data", "--bucket", "app-dta")

    assert code == 1, output
    assert logged(output, "Bucket not found", side="source", bucket="app-dta")
    assert logged(output, "Run finished", result="failed", buckets="0")
    assert not destination.buckets()


def test_a_named_bucket_the_destination_wont_show_stops_the_run(
    source, destination, config, run, faults
):
    """A 403 isn't a missing bucket, so it's never created on the strength of it."""
    source.put("app-data", OBJECTS)
    faults.fail("DESTINATION", "HeadBucket", code="403", status=403)

    code, output = run(config, "--bucket", "app-data")

    assert code == 1, output
    assert logged(output, "Bucket check failed", side="destination", bucket="app-data")
    assert not destination.buckets()


def test_exclusion_wins_over_a_named_bucket(source, destination, config, run):
    """exclude_buckets still applies when buckets are named."""
    source.put("app-data", OBJECTS)
    source.put("scratch", OBJECTS)
    config["sync"] = {
        "include_buckets": ["app-data", "scratch"],
        "exclude_buckets": ["scratch"],
    }

    code, output = run(config)

    assert code == 0, output
    assert destination.buckets() == ["app-data"]


def test_endpoints_and_keys_come_from_the_environment(
    source, destination, run, monkeypatch
):
    """A config file with neither endpoints nor keys, as in a Kubernetes Job."""
    source.put("app-data", OBJECTS)
    for side, endpoint in (("SOURCE", source), ("DESTINATION", destination)):
        monkeypatch.setenv(f"S3MIRROR_{side}_ENDPOINT_URL", endpoint.url)
        monkeypatch.setenv(f"S3MIRROR_{side}_ACCESS_KEY_ID", AWS_KEY_ID)
        monkeypatch.setenv(f"S3MIRROR_{side}_SECRET_ACCESS_KEY", AWS_SECRET)

    code, output = run({"sync": {"delete_extraneous": False}}, "--debug")

    assert code == 0, output
    assert destination.objects("app-data") == OBJECTS
    assert logged(output, "Settings", source_key="AKIA...MPLE")
    assert AWS_KEY_ID not in output
    assert AWS_SECRET not in output

    code, output = run({}, "--show-config")

    assert code == 0, output
    assert f'"endpoint_url": "{source.url}"' in output
    assert AWS_KEY_ID not in output
    assert AWS_SECRET not in output


def test_the_environment_wins_over_the_file(
    source, destination, config, run, monkeypatch
):
    """The file's endpoint is unreachable, so the run only works if it's overridden."""
    source.put("app-data", OBJECTS)
    config["source"]["endpoint_url"] = "http://127.0.0.1:9"
    monkeypatch.setenv("S3MIRROR_SOURCE_ENDPOINT_URL", source.url)

    code, output = run(config)

    assert code == 0, output
    assert destination.objects("app-data") == OBJECTS


@pytest.mark.parametrize(
    "name, value, problem",
    [
        (
            "S3MIRROR_SOURCE_ENDPOINT_URL",
            "s3.example.com",
            "S3MIRROR_SOURCE_ENDPOINT_URL must be a URL starting with http://",
        ),
        (
            "S3MIRROR_DESTINATION_SECRET_ACCESS_KEY",
            "",
            "S3MIRROR_DESTINATION_SECRET_ACCESS_KEY is set but empty",
        ),
    ],
    ids=["not-a-url", "empty"],
)
def test_a_bad_environment_value_is_a_config_error(
    destination, config, run, monkeypatch, name, value, problem
):
    """An empty secret from a missing Kubernetes key mustn't fall back to the file's."""
    monkeypatch.setenv(name, value)

    code, output = run(config)

    assert code == 1, output
    assert problem in output
    assert not run_started(output)
    assert not destination.buckets()
