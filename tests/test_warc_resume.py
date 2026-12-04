import copy
import io

import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from open_timemachine import ingest
from open_timemachine.core import digest


def write_warc(path, records):
    with path.open("wb") as stream:
        writer = WARCWriter(stream, gzip=True)
        for index, (kind, payload) in enumerate(records):
            kwargs = {}
            if kind == "response":
                kwargs["http_headers"] = StatusAndHeaders(
                    "200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1"
                )
            record = writer.create_warc_record(
                f"https://example.org/{index}", kind, payload=io.BytesIO(payload),
                warc_headers_dict={"WARC-Date": "2025-01-01T00:00:00Z"}, **kwargs,
            )
            writer.write_record(record)


class RecordingArchive:
    def __init__(self):
        self.captures, self.calls = {}, []
        self.fail_on = None
        self.fail_after_commit = False

    def add_capture(self, **fields):
        ordinal = fields["provenance"]["record"]
        self.calls.append(ordinal)
        identifier = digest(fields)
        if ordinal == self.fail_on:
            self.fail_on = None
            if self.fail_after_commit:
                self.captures[identifier] = fields
            raise RuntimeError("simulated interrupted write")
        self.captures[identifier] = fields
        return identifier


@pytest.fixture
def mixed_warc(tmp_path):
    path = tmp_path / "mixed.warc.gz"
    write_warc(path, [
        ("response", b"<p>First</p>"), ("resource", b"skip me"),
        ("response", b""), ("response", b"<p>Second</p>"), ("response", b"<p>Third</p>"),
    ])
    return path


@pytest.mark.parametrize("commit_before_failure", [False, True])
def test_resume_skips_extraction_and_preserves_full_counts_and_ids(mixed_warc, monkeypatch, commit_before_failure):
    expected = RecordingArchive()
    expected_stats = ingest.import_warc(expected, mixed_warc)
    actual = RecordingArchive()
    actual.fail_on, actual.fail_after_commit = 4, commit_before_failure
    checkpoints = []
    with pytest.raises(RuntimeError, match="interrupted write"):
        ingest.import_warc(actual, mixed_warc, on_checkpoint=checkpoints.append)
    checkpoint = checkpoints[-1]
    assert checkpoint["completed_record"] == 3
    assert checkpoint["complete"] is False
    assert checkpoint["stats"] == {
        "imported": 1, "skipped": 1, "rejected": 1,
        "errors": [{"location": "record 3", "error": "archived response has no extractable text"}],
    }
    extracted = []
    original = ingest._capture_fields

    def traced(record, provenance):
        extracted.append(provenance["record"])
        return original(record, provenance)

    monkeypatch.setattr(ingest, "_capture_fields", traced)
    actual_stats = ingest.import_warc(actual, mixed_warc, resume_checkpoint=checkpoint, on_checkpoint=checkpoints.append)
    assert extracted == [4, 5]
    assert actual_stats == expected_stats == {**checkpoint["stats"], "imported": 3}
    assert actual.captures == expected.captures
    assert actual.calls == [1, 4, 4, 5]
    assert checkpoints[-1]["completed_record"] == 5
    assert checkpoints[-1]["complete"] is True
    assert checkpoint["stats"]["imported"] == 1  # Caller-owned checkpoint was not mutated.


def test_checkpoint_interval_counts_all_record_types_and_eof(mixed_warc):
    checkpoints = []
    ingest.import_warc(RecordingArchive(), mixed_warc, on_checkpoint=checkpoints.append, checkpoint_every=2)
    assert [cp["completed_record"] for cp in checkpoints] == [2, 4, 5]
    assert [cp["complete"] for cp in checkpoints] == [False, False, True]
    assert all(sum(cp["stats"][key] for key in ("imported", "skipped", "rejected")) == cp["completed_record"] for cp in checkpoints)


def test_complete_checkpoint_replays_no_writes_and_retains_counts(mixed_warc, monkeypatch):
    checkpoints = []
    archive = RecordingArchive()
    expected = ingest.import_warc(archive, mixed_warc, on_checkpoint=checkpoints.append)
    initial_calls = list(archive.calls)

    def forbidden(*args):
        pytest.fail("completed prefix must not be extracted again")

    monkeypatch.setattr(ingest, "_capture_fields", forbidden)
    actual = ingest.import_warc(archive, mixed_warc, resume_checkpoint=checkpoints[-1])
    assert actual == expected
    assert archive.calls == initial_calls


@pytest.mark.parametrize("field,value,match", [
    ("input_sha256", "0" * 64, "input SHA-256"),
    ("extractor", "different-extractor", "extractor version"),
    ("format", "future-format", "checkpoint format"),
    ("completed_record", True, "record/completion"),
    ("completed_record", 8, "counts"),
    ("complete", "true", "record/completion"),
])
def test_incompatible_checkpoints_rejected_before_writes(mixed_warc, field, value, match):
    checkpoints = []
    ingest.import_warc(RecordingArchive(), mixed_warc, on_checkpoint=checkpoints.append)
    checkpoint = copy.deepcopy(checkpoints[-1])
    checkpoint[field] = value
    checkpoint.pop("checkpoint_sha256")
    checkpoint["checkpoint_sha256"] = digest(checkpoint)
    archive = RecordingArchive()
    with pytest.raises(ValueError, match=match):
        ingest.import_warc(archive, mixed_warc, resume_checkpoint=checkpoint)
    assert archive.calls == []


def test_changed_checkpoint_checksum_and_legacy_progress_rejected(mixed_warc):
    checkpoints = []
    ingest.import_warc(RecordingArchive(), mixed_warc, on_checkpoint=checkpoints.append)
    checkpoint = copy.deepcopy(checkpoints[-1])
    checkpoint["stats"]["imported"] += 1
    with pytest.raises(ValueError, match="checksum"):
        ingest.import_warc(RecordingArchive(), mixed_warc, resume_checkpoint=checkpoint)
    with pytest.raises(ValueError, match="invalid WARC checkpoint"):
        ingest.import_warc(RecordingArchive(), mixed_warc, resume_checkpoint={"last_record": 5})


def test_checkpoint_cannot_claim_premature_completion_or_extend_past_eof(mixed_warc):
    checkpoints = []
    ingest.import_warc(RecordingArchive(), mixed_warc, on_checkpoint=checkpoints.append, checkpoint_every=1)
    checkpoint = copy.deepcopy(checkpoints[0])
    checkpoint["complete"] = True
    checkpoint.pop("checkpoint_sha256")
    checkpoint["checkpoint_sha256"] = digest(checkpoint)
    archive = RecordingArchive()
    with pytest.raises(ValueError, match="does not reach WARC end"):
        ingest.import_warc(archive, mixed_warc, resume_checkpoint=checkpoint)
    assert archive.calls == []
    checkpoint = copy.deepcopy(checkpoints[-1])
    checkpoint["completed_record"] += 1
    checkpoint["stats"]["skipped"] += 1
    checkpoint.pop("checkpoint_sha256")
    checkpoint["checkpoint_sha256"] = digest(checkpoint)
    with pytest.raises(ValueError, match="exceeds WARC length"):
        ingest.import_warc(archive, mixed_warc, resume_checkpoint=checkpoint)
    assert archive.calls == []


def test_error_list_remains_capped_across_resume(tmp_path):
    path = tmp_path / "errors.warc.gz"
    write_warc(path, [("response", b"")] * 105 + [("response", b"<p>Last</p>")])
    archive, checkpoints = RecordingArchive(), []
    archive.fail_on = 106
    with pytest.raises(RuntimeError):
        ingest.import_warc(archive, path, on_checkpoint=checkpoints.append)
    assert checkpoints[-1]["completed_record"] == 105
    assert checkpoints[-1]["stats"]["rejected"] == 105
    assert len(checkpoints[-1]["stats"]["errors"]) == 100
    result = ingest.import_warc(archive, path, resume_checkpoint=checkpoints[-1])
    assert result["imported"] == 1
    assert result["rejected"] == 105
    assert len(result["errors"]) == 100


def test_callback_failure_never_marks_incomplete_archive_complete(mixed_warc):
    saved = []

    def fail_callback(checkpoint):
        saved.append(checkpoint)
        raise RuntimeError("database unavailable")

    archive = RecordingArchive()
    with pytest.raises(RuntimeError, match="database unavailable"):
        ingest.import_warc(archive, mixed_warc, on_checkpoint=fail_callback, checkpoint_every=1)
    assert archive.calls == [1]
    assert all(checkpoint["completed_record"] == 1 and not checkpoint["complete"] for checkpoint in saved)
