"""LLM Council worker for AI Bridge (Home Assistant OS add-on).

Claims only `worker:council` tasks from AI Bridge, runs a 3-stage council on
free OpenRouter models (same flow as karpathy/llm-council: every model answers,
every model ranks the anonymised answers, the chairman writes the final answer)
and returns that answer to the bridge.

Standard library only, so the add-on image needs nothing beyond Python.
Secrets come from the add-on options and are never logged.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

log = logging.getLogger("llm-council")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
RETRYABLE = {408, 429, 500, 502, 503, 504}
ALLOWED_DATA = {"public", "redacted"}
DEFAULT_MODELS = (
    "nvidia/nemotron-3-ultra-550b-a55b:free,particle-ai/particle-1:free,"
    "recursive/flint-v1.1:free,nvidia/nemotron-3.5-super-vl:free"
)
DEFAULT_CHAIRMAN = "nvidia/nemotron-3-ultra-550b-a55b:free"


@dataclass
class Settings:
    bridge_url: str
    bridge_token: str
    openrouter_key: str
    models: list[str]
    chairman: str
    poll_seconds: int = 20
    request_timeout: int = 240
    lease_seconds: int = 300
    backoff_seconds: int = 1200  # past the bridge fallback window (900 s)
    worker_id: str = field(default_factory=socket.gethostname)


def load_settings(path: str = "/data/options.json") -> Settings:
    with open(path, encoding="utf-8") as fh:
        o = json.load(fh)
    models = [m.strip() for m in (o.get("council_models") or DEFAULT_MODELS).split(",") if m.strip()]
    return Settings(
        bridge_url=(o.get("bridge_url") or "").rstrip("/"),
        bridge_token=o.get("bridge_token") or "",
        openrouter_key=o.get("openrouter_api_key") or "",
        models=models,
        chairman=(o.get("chairman_model") or DEFAULT_CHAIRMAN).strip(),
        poll_seconds=max(5, int(o.get("poll_seconds") or 20)),
        request_timeout=max(30, int(o.get("request_timeout") or 240)),
    )


# ── HTTP ──────────────────────────────────────────────────────────────────────
class HttpError(RuntimeError):
    def __init__(self, status: int, text: str):
        super().__init__(f"HTTP {status}: {text[:200]}")
        self.status = status


def post_json(url: str, body: dict, token: str, timeout: float, extra: dict | None = None) -> dict:
    data = json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(extra or {})}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raise HttpError(exc.code, exc.read().decode(errors="replace")) from None


# ── Council ───────────────────────────────────────────────────────────────────
@dataclass
class Usage:
    calls: int = 0
    failed: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    errors: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, ok: bool, usage: dict | None = None, model: str = "", error: str = ""):
        with self.lock:
            self.calls += 1
            if not ok:
                self.failed += 1
                self.errors[model] = error[:120]
            if usage:
                self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.completion_tokens += int(usage.get("completion_tokens") or 0)


class Council:
    def __init__(self, settings: Settings, send=post_json, sleep=time.sleep):
        self.s = settings
        self.send = send
        self.sleep = sleep
        self.usage = Usage()

    def ask(self, model: str, prompt: str) -> str | None:
        """One model, one retry on a retryable error or an empty answer."""
        body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
        for attempt in (1, 2):
            try:
                data = self.send(OPENROUTER_URL, body, self.s.openrouter_key,
                                 self.s.request_timeout, {"X-Title": "LLM Council (AI Bridge)"})
            except HttpError as exc:
                self.usage.add(False, model=model, error=str(exc))
                if exc.status in RETRYABLE and attempt == 1:
                    self.sleep(3)
                    continue
                return None
            except Exception as exc:  # timeout, DNS, bad JSON
                self.usage.add(False, model=model, error=type(exc).__name__)
                if attempt == 1:
                    continue
                return None
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
            if not content:
                self.usage.add(False, data.get("usage"), model, "empty response")
                if attempt == 1:
                    continue
                return None
            self.usage.add(True, data.get("usage"))
            return content
        return None

    def ask_all(self, prompt: str) -> dict[str, str]:
        with ThreadPoolExecutor(max_workers=len(self.s.models)) as pool:
            answers = list(pool.map(lambda m: self.ask(m, prompt), self.s.models))
        return {m: a for m, a in zip(self.s.models, answers) if a}

    def run(self, query: str) -> dict:
        stage1 = self.ask_all(query)
        if not stage1:
            return {"ok": False, "error": "no council model answered"}
        labels = {f"Response {chr(65 + i)}": m for i, m in enumerate(stage1)}
        stage2 = self.ask_all(ranking_prompt(query, list(stage1.values())))
        ranking = aggregate_rankings(stage2, labels)
        prompt = chairman_prompt(query, stage1, stage2)
        candidates = [self.s.chairman] + [m for m in stage1 if m != self.s.chairman]
        for model in candidates:
            final = self.ask(model, prompt)
            if final:
                return {"ok": True, "answer": final, "chairman": model,
                        "answered": list(stage1), "ranking": ranking}
        # Chairman and every stand-in failed: the best-ranked answer is still useful.
        best = ranking[0]["model"] if ranking else next(iter(stage1))
        return {"ok": True, "answer": stage1[best], "chairman": None,
                "answered": list(stage1), "ranking": ranking}


def ranking_prompt(query: str, answers: list[str]) -> str:
    text = "\n\n".join(f"Response {chr(65 + i)}:\n{a}" for i, a in enumerate(answers))
    return f"""You are evaluating different responses to the following question:

Question: {query}

Here are the responses from different models (anonymized):

{text}

Your task:
1. First, evaluate each response individually. For each response, explain what it does well and what it does poorly.
2. Then, at the very end of your response, provide a final ranking.

IMPORTANT: Your final ranking MUST be formatted EXACTLY as follows:
- Start with the line "FINAL RANKING:" (all caps, with colon)
- Then list the responses from best to worst as a numbered list
- Each line should be: number, period, space, then ONLY the response label (e.g., "1. Response A")
- Do not add any other text or explanations in the ranking section

Now provide your evaluation and ranking:"""


def chairman_prompt(query: str, stage1: dict[str, str], stage2: dict[str, str]) -> str:
    s1 = "\n\n".join(f"Model: {m}\nResponse: {a}" for m, a in stage1.items())
    s2 = "\n\n".join(f"Model: {m}\nRanking: {r}" for m, r in stage2.items())
    return f"""You are the Chairman of an LLM Council. Multiple AI models have provided responses to a user's question, and then ranked each other's responses.

Original Question: {query}

STAGE 1 - Individual Responses:
{s1}

STAGE 2 - Peer Rankings:
{s2}

Your task as Chairman is to synthesize all of this information into a single, comprehensive, accurate answer to the user's original question. Consider:
- The individual responses and their insights
- The peer rankings and what they reveal about response quality
- Any patterns of agreement or disagreement

Answer in the language of the original question. Provide a clear, well-reasoned final answer that represents the council's collective wisdom:"""


def parse_ranking(text: str) -> list[str]:
    section = text.split("FINAL RANKING:", 1)[1] if "FINAL RANKING:" in text else text
    numbered = re.findall(r"\d+\.\s*(Response [A-Z])", section)
    return numbered or re.findall(r"Response [A-Z]", section)


def aggregate_rankings(stage2: dict[str, str], labels: dict[str, str]) -> list[dict]:
    positions = defaultdict(list)
    for text in stage2.values():
        seen = set()
        for pos, label in enumerate(parse_ranking(text), start=1):
            if label in labels and label not in seen:
                seen.add(label)
                positions[labels[label]].append(pos)
    out = [{"model": m, "average_rank": round(sum(p) / len(p), 2), "votes": len(p)}
           for m, p in positions.items()]
    return sorted(out, key=lambda r: r["average_rank"])


def build_query(task: dict) -> str:
    parts = [task.get("task") or ""]
    if task.get("context"):
        parts.append(f"Context:\n{task['context']}")
    if task.get("expected"):
        parts.append(f"Expected output:\n{task['expected']}")
    return "\n\n".join(p for p in parts if p.strip())


def format_result(outcome: dict) -> str:
    lines = [outcome["answer"].strip(), "", "---", "Council:"]
    lines.append(f"- answered: {', '.join(outcome['answered'])}")
    lines.append(f"- chairman: {outcome['chairman'] or 'none (best-ranked answer returned)'}")
    if outcome["ranking"]:
        lines.append("- ranking: " + ", ".join(
            f"{r['model']} ({r['average_rank']})" for r in outcome["ranking"]))
    return "\n".join(lines)


# ── Bridge loop ───────────────────────────────────────────────────────────────
class Worker:
    def __init__(self, settings: Settings, send=post_json, sleep=time.sleep):
        self.s = settings
        self.send = send
        self.sleep = sleep

    def bridge(self, path: str, body: dict) -> dict:
        return self.send(self.s.bridge_url + path, body, self.s.bridge_token, 30)

    def claim(self) -> dict:
        return self.bridge("/workers/claim", {"worker_id": self.s.worker_id,
                                              "lease_seconds": self.s.lease_seconds,
                                              "agents": ["worker:council"]})

    def _heartbeat(self, task_id: str, lease: str, stop: threading.Event):
        while not stop.wait(self.s.lease_seconds / 3):
            try:
                self.bridge(f"/tasks/{task_id}/heartbeat",
                            {"lease_token": lease, "lease_seconds": self.s.lease_seconds})
            except Exception as exc:
                log.warning("heartbeat failed for %s: %s", task_id, type(exc).__name__)

    def handle(self, claimed: dict) -> str:
        """Run one claimed task. Returns 'done', 'error' or 'released'."""
        task, lease = claimed["task"], claimed["lease_token"]
        task_id = task["id"]
        if task.get("data_class") not in ALLOWED_DATA:
            self.bridge(f"/tasks/{task_id}/complete", {
                "lease_token": lease,
                "error": "worker:council takes only public or redacted data"})
            return "error"
        stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(task_id, lease, stop), daemon=True)
        beat.start()
        started = time.monotonic()
        council = Council(self.s, send=self.send, sleep=self.sleep)
        try:
            outcome = council.run(build_query(task))
        finally:
            stop.set()
        u = council.usage
        if not outcome["ok"]:
            # Leave the lease to expire: AI Bridge then hands the task to the
            # general worker (worker:lead) after its fallback window.
            log.warning("council failed for %s (%s); releasing to fallback", task_id,
                        "; ".join(f"{m}: {e}" for m, e in u.errors.items()))
            return "released"
        metrics = {
            "model": outcome["chairman"] or "council",
            "models": outcome["answered"][:10],
            "llm_calls": u.calls, "failed_calls": u.failed,
            "prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
        self.bridge(f"/tasks/{task_id}/complete", {
            "lease_token": lease, "result": format_result(outcome), "metrics": metrics})
        log.info("task %s done in %ss, %s calls", task_id, metrics["latency_ms"] // 1000, u.calls)
        return "done"

    def run_forever(self):
        log.info("LLM Council worker %s: %d models, chairman %s",
                 self.s.worker_id, len(self.s.models), self.s.chairman)
        failures = 0
        while True:
            try:
                claimed = self.claim()
                failures = 0
            except Exception as exc:
                failures = min(failures + 1, 6)
                log.warning("claim failed: %s", exc if isinstance(exc, HttpError) else type(exc).__name__)
                self.sleep(min(300, self.s.poll_seconds * 2 ** failures))
                continue
            if not claimed.get("task"):
                self.sleep(self.s.poll_seconds)
                continue
            try:
                state = self.handle(claimed)
            except Exception as exc:
                log.error("task failed: %s", type(exc).__name__)
                state = "released"
            if state == "released":
                self.sleep(self.s.backoff_seconds)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = load_settings(os.getenv("OPTIONS_FILE", "/data/options.json"))
    missing = [n for n, v in (("bridge_url", s.bridge_url), ("bridge_token", s.bridge_token),
                              ("openrouter_api_key", s.openrouter_key)) if not v]
    if missing:
        log.error("Fill in the add-on Configuration: %s", ", ".join(missing))
        raise SystemExit(1)
    Worker(s).run_forever()


if __name__ == "__main__":
    main()
