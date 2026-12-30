"""Offline tests for the council worker: fake bridge and fake OpenRouter."""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import council_worker as cw  # noqa: E402

MODELS = ["m/a", "m/b", "m/c"]


def settings(**kw):
    base = dict(bridge_url="https://bridge", bridge_token="t", openrouter_key="k",
                models=list(MODELS), chairman="m/a", lease_seconds=300)
    base.update(kw)
    return cw.Settings(**base)


class Fake:
    """Answers OpenRouter by model and prompt stage; records bridge calls."""

    def __init__(self, fail=(), chairman_fails=False, all_fail=False):
        self.fail = set(fail)
        self.chairman_fails = chairman_fails
        self.all_fail = all_fail
        self.bridge_calls = []
        self.lock = threading.Lock()
        self.claims = []

    def __call__(self, url, body, token, timeout, extra=None):
        if url == cw.OPENROUTER_URL:
            model, prompt = body["model"], body["messages"][0]["content"]
            if self.all_fail or model in self.fail:
                raise cw.HttpError(429, "rate limited")
            if "Chairman" in prompt:
                if self.chairman_fails:
                    raise cw.HttpError(503, "down")
                return {"choices": [{"message": {"content": f"FINAL by {model}"}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
            if "FINAL RANKING" in prompt:
                return {"choices": [{"message": {"content":
                        "A ok\nFINAL RANKING:\n1. Response B\n2. Response A\n3. Response C"}}]}
            return {"choices": [{"message": {"content": f"answer from {model}"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
        with self.lock:
            self.bridge_calls.append((url, body))
        if url.endswith("/workers/claim"):
            self.claims.append(body)
            return {"task": None}
        return {"ok": True}


def claimed(data_class="public"):
    return {"task": {"id": "t1", "task": "Which is better?", "context": "ctx",
                     "expected": "short", "data_class": data_class},
            "lease_token": "lease"}


def test_full_council_completes_with_chairman_answer():
    fake = Fake()
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    assert w.handle(claimed()) == "done"
    url, body = fake.bridge_calls[-1]
    assert url == "https://bridge/tasks/t1/complete"
    assert body["lease_token"] == "lease"
    assert body["result"].startswith("FINAL by m/a")
    assert "ranking: m/b (1.0)" in body["result"]
    assert body["metrics"]["model"] == "m/a"
    assert body["metrics"]["llm_calls"] == 7  # 3 answers + 3 rankings + chairman
    assert body["metrics"]["failed_calls"] == 0


def test_failed_member_is_skipped_and_chairman_stand_in_used():
    fake = Fake(fail={"m/a"})
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    assert w.handle(claimed()) == "done"
    body = fake.bridge_calls[-1][1]
    assert body["result"].startswith("FINAL by m/b")
    assert "answered: m/b, m/c" in body["result"]
    assert body["metrics"]["failed_calls"] >= 2


def test_chairman_and_stand_ins_down_returns_best_ranked_answer():
    fake = Fake(chairman_fails=True)
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    assert w.handle(claimed()) == "done"
    body = fake.bridge_calls[-1][1]
    assert body["result"].startswith("answer from m/b")
    assert "chairman: none" in body["result"]


def test_total_failure_releases_task_without_completing():
    fake = Fake(all_fail=True)
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    assert w.handle(claimed()) == "released"
    assert not any(u.endswith("/complete") for u, _ in fake.bridge_calls)


def test_private_data_is_refused():
    fake = Fake()
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    assert w.handle(claimed(data_class="private")) == "error"
    body = fake.bridge_calls[-1][1]
    assert "error" in body and "result" not in body


def test_claim_asks_only_for_council_tasks():
    fake = Fake()
    w = cw.Worker(settings(), send=fake, sleep=lambda s: None)
    w.claim()
    assert fake.claims[-1]["agents"] == ["worker:council"]
    assert fake.claims[-1]["lease_seconds"] == 300


def test_parse_ranking_and_aggregate():
    labels = {"Response A": "x", "Response B": "y"}
    stage2 = {"r1": "blah\nFINAL RANKING:\n1. Response B\n2. Response A",
              "r2": "FINAL RANKING:\n1. Response A\n2. Response B\n3. Response A"}
    agg = cw.aggregate_rankings(stage2, labels)
    assert [r["model"] for r in agg] == ["x", "y"] or [r["model"] for r in agg] == ["y", "x"]
    assert all(r["average_rank"] == 1.5 for r in agg)


def test_build_query_includes_context_and_expected():
    q = cw.build_query({"task": "T", "context": "C", "expected": "E"})
    assert q == "T\n\nContext:\nC\n\nExpected output:\nE"


def test_load_settings_reads_options(tmp_path):
    p = tmp_path / "options.json"
    p.write_text('{"bridge_url": "https://b/", "bridge_token": "x", "openrouter_api_key": "y",'
                 ' "council_models": "a, b ,", "chairman_model": "a", "poll_seconds": 1}')
    s = cw.load_settings(str(p))
    assert s.bridge_url == "https://b" and s.models == ["a", "b"] and s.poll_seconds == 5
