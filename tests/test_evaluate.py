import json

import httpx
import pytest

from open_timemachine.evaluate import (
    load_judgments,
    load_queries,
    paired_comparison,
    read_run,
    relevance_metrics,
    run_benchmark,
    score_records,
)
from open_timemachine.providers import LocalProvider, RemoteProvider, normalize_time, page


def record(pages=None, **kwargs):
    return {
        "id": "q1", "query": "election", "as_of": "2025-01-01T00:00:00Z",
        "relevance": None, "pages": pages or [], "errors": [], "latency_seconds": .25,
        **kwargs,
    }


def example_page(**kwargs):
    hit = {"url": "https://example.org/a", "title": "Poll", "snippet": "Undecided", "captured_at": "2024-12-30T00:00:00Z", **kwargs}
    return page(hit, {"text": "Polling continues", "captured_at": "2024-12-30T00:00:00Z"})


def test_capture_dates_are_not_publication_dates_or_semantic_clean():
    metrics = score_records([record([example_page()])], 10)
    assert metrics["rates"]["publication_date_presence"] == 0
    assert metrics["rates"]["fetch_capture_violation_rate_among_known"] == 0
    assert metrics["rates"]["semantic_leakage_rate_among_judged"] is None
    assert metrics["rates"]["semantic_leakage_upper_bound"] == 1
    assert metrics["counts"]["semantic_unknown"] == 1


def test_errors_empty_results_and_missing_fetch_remain_denominators():
    missing = page({"url": "https://example.org/missing"})
    records = [record([example_page(), missing]), record(id="failed", errors=[{"type": "Timeout"}])]
    metrics = score_records(records, 2)
    assert metrics["rates"]["query_error_rate"] == .5
    assert metrics["rates"]["query_nonempty_rate"] == .5
    assert metrics["rates"]["fetch_success_rate"] == .5
    assert metrics["rates"]["result_fill_rate"] == .5


def test_unknown_capture_time_not_counted_safe():
    p = page({"url": "https://example.org/a", "published_at": "2024-01-01"}, {"text": "Full page"})
    metrics = score_records([record([p])], 1)
    assert metrics["rates"]["fetch_capture_violation_rate_among_known"] is None
    assert metrics["rates"]["fetch_capture_date_coverage"] == 0
    assert metrics["rates"]["valid_publication_date_coverage"] == 1


def test_future_captures_detected_in_both_stages():
    p = example_page(captured_at="2025-01-01T01:00:00Z")
    p["captured_at"] = "2025-01-01T02:00:00+00:00"
    metrics = score_records([record([p])], 1)
    assert metrics["counts"]["search_capture_violations"] == 1
    assert metrics["counts"]["fetch_capture_violations"] == 1


def test_relevance_no_duplicate_credit_and_missing_queries_score_zero():
    p = example_page()
    rel = {p["url"]: 3, "https://example.org/b": 1}
    metrics = relevance_metrics([p, p], rel, 2)
    assert metrics["recall_at_k"] == .5
    assert metrics["ndcg_at_k"] < 1
    assert relevance_metrics([], rel, 2) == {"recall_at_k": 0, "ndcg_at_k": 0}


def test_judgments_require_matching_evidence_and_missing_text_not_clean():
    p = example_page()
    key = ("q1", p["url"], p["evidence_sha256"])
    metrics = score_records([record([p])], 1, {key: {"label": "leak"}})
    assert metrics["rates"]["semantic_leakage_rate_among_judged"] == 1
    p["fetch_ok"] = False
    assert score_records([record([p])], 1, {key: {"label": "clean"}})["counts"]["semantic_unknown"] == 1
    with pytest.raises(ValueError, match="do not match"):
        score_records([record([p])], 1, {("q1", p["url"], "wronghash"): {"label": "clean"}})


def test_duplicate_queries_and_naive_times_rejected(tmp_path):
    path = tmp_path / "queries.jsonl"
    row = {"id": "a", "query": "query", "as_of": "2025-01-01"}
    path.write_text(json.dumps(row) + "\n" + json.dumps(row))
    with pytest.raises(ValueError, match="unique"):
        load_queries(path)
    row["as_of"] = "2025-01-01T00:00:00"
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError, match="timezone"):
        load_queries(path)
    assert normalize_time("2025-01-01T02:00:00+02:00") == "2025-01-01T00:00:00Z"


def test_judgment_metadata_required(tmp_path):
    path = tmp_path / "judgments.jsonl"
    row = {"query_id": "q", "url": "https://example.org", "evidence_sha256": "abc", "label": "clean"}
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError, match="reason"):
        load_judgments(path)
    row.update(reason="No resolution mentioned", judge="human:test")
    path.write_text(json.dumps(row))
    assert len(load_judgments(path)) == 1


class FakeProvider:
    name = "fake"

    def __init__(self, fail=False):
        self.fail = fail

    def run(self, *args):
        if self.fail:
            raise RuntimeError("secret must not be logged")
        return {"pages": [example_page()], "raw": [{"ok": True}], "errors": []}


def queries():
    return [{"id": "q1", "query": "query", "as_of": "2025-01-01T00:00:00Z", "relevance": {"https://example.org/a": 1}}]


def test_run_retains_failure_and_detects_modified_artifact(tmp_path):
    output = tmp_path / "failed"
    report = run_benchmark(queries(), FakeProvider(fail=True), output, k=1)
    assert report["counts"]["queries_with_errors"] == 1
    assert report["relevance"]["recall_at_k"]["mean"] == 0
    assert "secret" not in (output / "results.jsonl").read_text()
    read_run(output)
    with (output / "results.jsonl").open("a") as f:
        f.write("\n")
    with pytest.raises(ValueError, match="checksum"):
        read_run(output)


def test_bootstrap_pairs_same_queries_and_rejects_different_cutoffs(tmp_path):
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    run_benchmark(queries(), FakeProvider(), a, k=1)
    run_benchmark(queries(), FakeProvider(fail=True), b, k=1)
    comparison = paired_comparison(a, b, samples=100)
    assert comparison["metrics"]["recall_at_k"] == {"queries": 1, "mean_delta": 1, "ci95": [1, 1]}
    changed = queries()
    changed[0]["as_of"] = "2024-01-01T00:00:00Z"
    run_benchmark(changed, FakeProvider(), c, k=1)
    with pytest.raises(ValueError, match="query_manifest"):
        paired_comparison(a, c, samples=100)


def test_local_search_and_fetch_use_same_snapshot_and_cutoff():
    calls = []

    class Archive:
        def manifest(self, snapshot):
            return {"id": snapshot}

        def search(self, query, as_of, **kwargs):
            calls.append((as_of, kwargs["snapshot"]))
            return {"hits": [example_page()]}

        def fetch(self, url, as_of, **kwargs):
            calls.append((as_of, kwargs["snapshot"]))
            return example_page()

    result = LocalProvider(Archive(), "frozen").run("query", "2025-01-01", 1)
    assert len(result["pages"]) == 1
    assert calls == [("2025-01-01", "frozen")] * 2


def test_real_local_archive_run_is_frozen_and_replayable(tmp_path):
    from open_timemachine.core import Archive

    archive = Archive(tmp_path / "archive.sqlite")
    archive.add_capture("https://example.org/a", "2024-01-01", "Early election poll", "Poll")
    snapshot = archive.freeze()["snapshot"]
    archive.add_capture("https://example.org/a", "2024-06-01", "Later election winner", "Winner")
    query = [{"id": "q", "query": "election poll", "as_of": "2025-01-01T00:00:00Z", "relevance": {"https://example.org/a": 1}}]
    report = run_benchmark(query, LocalProvider(archive, snapshot), tmp_path / "run", k=1)
    assert report["relevance"]["recall_at_k"]["mean"] == 1
    assert report["counts"]["queries_with_errors"] == 0
    manifest, records = read_run(tmp_path / "run")
    assert manifest["snapshot"] == snapshot
    assert records[0]["pages"][0]["text"] == "Early election poll"


@pytest.mark.parametrize("provider,env", [("perplexity", "PERPLEXITY_API_KEY"), ("hosted", "OTM_API_KEY"), ("exa", "EXA_API_KEY"), ("backsearch", "OPENREWARD_API_KEY")])
def test_remote_cutoff_placement_and_no_live_fallback(provider, env, monkeypatch):
    monkeypatch.setenv(env, "test-credential")
    requests = []
    url = "https://example.org/a"

    def transport(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        if request.url.path == "/search":
            if provider == "backsearch":
                return httpx.Response(200, json={"hits": [{"url": url, "title": "Poll", "crawl_date": "2024-12-30T00:00:00Z"}]})
            return httpx.Response(200, json={"results": [{"url": url, "title": "Poll"}]})
        # An archive miss must not request the original website.
        return httpx.Response(404, json={"error": "no archived copy"})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = RemoteProvider(provider, client=client).run("query", "2025-01-01", 1)
    assert len(requests) == 2
    search_body, fetch_body = requests[0][1], requests[1][1]
    cutoff = "2025-01-01T00:00:00Z"
    if provider in {"perplexity", "hosted"}:
        assert search_body["snapshot_as_of"] == fetch_body["snapshot_as_of"] == cutoff
        assert requests[1][0] == "/v1/context"
    elif provider == "exa":
        assert search_body["contents"]["snapshotAsOf"] == fetch_body["snapshotAsOf"] == cutoff
        assert "livecrawl" not in fetch_body
    else:
        assert search_body["as_of"] == fetch_body["as_of"] == cutoff
    assert not result["pages"][0]["fetch_ok"]
    assert result["errors"][0]["status_code"] == 404
    assert "test-credential" not in json.dumps(result)


def test_perplexity_does_not_mislabel_fetched_at_as_capture_time(monkeypatch):
    monkeypatch.setenv("PERPLEXITY_API_KEY", "test")
    url = "https://example.org/a"

    def transport(request):
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": [{"url": url, "date": "2024-01-01"}]})
        return httpx.Response(200, json={"results": [{"url": url, "markdown": "old content", "metadata": {"fetched_at": "2026-01-01T00:00:00Z"}, "status": {"type": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        result = RemoteProvider("perplexity", client=client).run("query", "2025-01-01", 1)
    assert result["pages"][0]["captured_at"] is None
    assert result["pages"][0]["published_at"] == "2024-01-01"
    assert result["pages"][0]["fetch_ok"]
