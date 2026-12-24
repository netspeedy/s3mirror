"""The log format every netspeedy program shares: console, JSON and the journal."""

# pytest passes fixtures as arguments, so a test that needs several takes several.
# pylint: disable=too-many-arguments,too-many-positional-arguments

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import s3mirror
from tests.conftest import logged

PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z (DEBUG|INFO |WARN |ERROR) ", re.M
)
COMPONENT = re.compile(r"^[a-z0-9][a-z0-9 ]{9} ")


def held_deletes(source, destination, config) -> dict:
    """A run with an info line, a warning and an error: a source whose certificates
    aren't checked, and deletes over the limit."""
    destination.put("backups", {f"day{n}.tar": b"old" for n in range(4)})
    source.put("backups", {"day3.tar": b"old"})
    config["source"]["verify_ssl"] = False
    config["sync"] = {"max_delete_percent": 50}
    return config


def levels(text: str) -> set:
    """The level of each console line."""
    return {line[21:26].strip() for line in text.splitlines()}


def test_console_lines_carry_the_time_level_and_component(
    source, destination, config, run_streams, tmp_path
):
    """Info goes to standard output and warnings and errors to standard error, every
    line with its UTC time, level and component, and the Run started line first. The
    log file gets the same lines and the debug ones, and takes nothing off the
    console."""
    log_file = tmp_path / "s3mirror.log"
    held_deletes(source, destination, config)

    code, out, err = run_streams(config, "--log-file", str(log_file))

    assert code == 1
    for line in out.splitlines() + err.splitlines():
        assert PREFIX.match(line) and COMPONENT.match(line[27:]), line
    assert levels(out) == {"INFO"} and levels(err) == {"WARN", "ERROR"}
    started = logged(out.splitlines()[0], "Run started")
    assert started and started[0]["component"] == "sync", out
    assert started[0]["version"] == started[0]["build"] == s3mirror.__version__
    warned = r"^\S+ WARN  sync       TLS verification off \| side=source$"
    assert re.search(warned, err, re.M), err
    assert re.search(
        r"^\S+ ERROR bucket     Deletes held back \| bucket=backups ", err, re.M
    )
    assert len(logged(out, "Run finished")) == 1
    written = log_file.read_text(encoding="utf-8").splitlines()
    assert all(PREFIX.match(line) for line in written), written
    assert levels("\n".join(written)) == {"DEBUG", "INFO", "WARN", "ERROR"}
    shown = [line for line in written if line[21:26] != "DEBUG"]
    assert sorted(shown) == sorted(out.splitlines() + err.splitlines())


def test_a_log_file_that_cannot_be_opened_is_one_error_line(
    config, run_streams, tmp_path
):
    """A log file s3mirror can't open stops the run with one line in the format on
    standard error, not a traceback."""
    path = str(tmp_path / "missing" / "s3mirror.log")

    code, out, err = run_streams(config, "--log-file", path)

    assert code == 1 and not out
    assert len(err.splitlines()) == 1 and PREFIX.match(err), err
    assert logged(err, "Log file unusable", path=path)


def test_every_line_of_a_traceback_carries_the_prefix(
    source, config, run_streams, monkeypatch
):
    """The formatter prefixes each line of a multi-line record, not the call site."""
    source.put("backups", {"day0.tar": b"old"})

    def broken(_mirror):
        raise RuntimeError("the listing came back as\nmore than one line")

    monkeypatch.setattr(s3mirror.S3Mirror, "mirror_all_buckets", broken)

    code, out, err = run_streams(config)

    assert code == 1
    errors = err.splitlines()
    assert len(errors) > 3 and all(
        re.match(r"^\S+Z ERROR sync       ", line) for line in errors
    ), err
    assert any(line.endswith("Traceback (most recent call last):") for line in errors)
    assert errors[-1].endswith("more than one line")
    assert logged(out, "Run finished", result="failed")


def test_json_lines_carry_the_same_events(
    source, destination, config, run_streams, monkeypatch
):
    """S3MIRROR_LOG_FORMAT=json gives one object a line, with numbers kept as numbers;
    an unknown format is warned about once and logs as console."""
    held_deletes(source, destination, config)
    monkeypatch.setenv("S3MIRROR_LOG_FORMAT", "json")

    code, out, err = run_streams(config)

    assert code == 1
    records = [json.loads(line) for line in out.splitlines() + err.splitlines()]
    assert all(
        list(record)[:4] == ["time", "level", "component", "msg"] for record in records
    )
    first = records[0]
    assert first["msg"] == "Run started" and first["workers"] == 20
    assert first["version"] == first["build"] == s3mirror.__version__
    held = next(record for record in records if record["msg"] == "Deletes held back")
    assert held["level"] == "ERROR" and held["deletes"] == 3
    assert {json.loads(line)["level"] for line in err.splitlines()} == {"WARN", "ERROR"}

    monkeypatch.setenv("S3MIRROR_LOG_FORMAT", "xml")
    _, out, err = run_streams(config)

    assert len(logged(err, "Unknown S3MIRROR_LOG_FORMAT, logging as console")) == 1
    assert out.splitlines() and all(PREFIX.match(line) for line in out.splitlines())


def test_the_journal_gets_priorities_instead_of_the_time(
    source, destination, config, tmp_path
):
    """On systemd's journal, which JOURNAL_STREAM names, each line starts with its
    sd-daemon priority and leaves the time to the journal."""
    held_deletes(source, destination, config)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    journal = tmp_path / "journal"
    with open(journal, "w", encoding="utf-8") as stream:
        identity = os.fstat(stream.fileno())
        subprocess.run(
            [sys.executable, str(Path(s3mirror.__file__)), "--config", str(path)],
            stdout=stream,
            stderr=stream,
            env={
                **os.environ,
                "JOURNAL_STREAM": f"{identity.st_dev}:{identity.st_ino}",
            },
            check=False,
        )

    lines = journal.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("<6>INFO  sync       Run started | version="), lines
    assert all(
        re.match(r"<[3467]>(DEBUG|INFO |WARN |ERROR) \S", line) for line in lines
    )
    assert "<4>WARN  sync       TLS verification off | side=source" in lines
    assert any(
        line.startswith("<3>ERROR bucket     Deletes held back |") for line in lines
    )


def test_classic_logs_as_console(source, config, run_streams):
    """--log-format classic, the output before 1.4.0, still runs: it's warned about
    once and the run logs as console."""
    source.put("backups", {"day0.tar": b"old"})

    code, out, err = run_streams(config, "--log-format", "classic")

    assert code == 0
    assert len(logged(err, "Log format retired, logging as console")) == 1
    assert out.splitlines() and all(PREFIX.match(line) for line in out.splitlines())
