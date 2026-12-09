"""LLM relevance triage, vendor-agnostic via LiteLLM.

Any LiteLLM model string works: "anthropic/claude-opus-5-5", "openai/gpt-5",
"ollama/llama3.1" (local), etc. Credentials come from the usual environment
variables (ANTHROPIC_API_KEY, OPENAI_API_KEY, ...).

Modes:
  hybrid  relevant/irrelevant verdicts are applied; 'unsure' papers go to the
          human review queue.
  auto    like hybrid, but 'unsure' is recorded as irrelevant (conservative:
          the crawl only grows through papers the LLM is confident about).
A human verdict always overrides the LLM (see db.resolve_status).
"""
from __future__ import annotations

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from . import db

DEFAULT_MODEL = "anthropic/claude-opus-5-5"
MODES = ("hybrid", "auto")
EST_OUTPUT_TOKENS = 300  # verdict JSON + any reasoning tokens; rough
MAX_TOKENS = 4000        # headroom for models that think before answering

SYSTEM_PROMPT = """\
You are screening papers for a literature review. Decide whether each paper is \
relevant to the research topic below.

<topic>
{topic}
</topic>

<seed_papers>
These starter papers define the topic and are definitely relevant:
{seeds}
</seed_papers>

Answer with exactly one label:
- "relevant": the paper clearly addresses the topic and would plausibly be cited \
in this review's related-work section.
- "irrelevant": the paper is clearly outside the topic.
- "unsure": anything else, including partial overlap, a missing or uninformative \
abstract, or a judgment call. A human will review these, so when in doubt, \
answer "unsure" rather than guessing.

Respond with only a JSON object, no other text:
{{"label": "relevant" | "irrelevant" | "unsure", "reason": "<one short sentence>"}}"""


def build_system_prompt(conn: sqlite3.Connection, topic: str) -> str:
    seeds = conn.execute(
        "SELECT title, year FROM v_papers WHERE status = 'seed' ORDER BY title"
    ).fetchall()
    seed_lines = "\n".join(f"- {r['title']} ({r['year'] or 'n.d.'})" for r in seeds) or "- (none)"
    return SYSTEM_PROMPT.format(topic=topic.strip(), seeds=seed_lines)


def paper_message(conn: sqlite3.Connection, row) -> str:
    authors = json.loads(row["authors_json"]) if row["authors_json"] else []
    if len(authors) > 10:
        authors = authors[:10] + ["et al."]
    via = db.found_via(conn, row["id"])
    lines = [
        f"Title: {row['title'] or '(untitled)'}",
        f"Authors: {', '.join(authors) or 'unknown'}",
        f"Venue: {row['venue'] or 'unknown'} ({row['year'] or 'n.d.'})",
        f"Abstract: {row['abstract'] or '(no abstract available)'}",
    ]
    if via:
        lines.append("Connections to papers already judged relevant:")
        lines += [f"- {'cites' if d == 'cites' else 'is cited by'}: {t}" for d, t in via[:8]]
    return "\n".join(lines)


@dataclass
class Verdict:
    paper_id: str
    label: str
    reason: str
    cost: float = 0.0


@dataclass
class TriageResult:
    verdicts: list[Verdict] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)  # (paper_id, error)
    stopped_for_budget: bool = False

    @property
    def cost(self) -> float:
        return sum(v.cost for v in self.verdicts)


def parse_verdict(text: str) -> tuple[str, str]:
    """Pull {"label", "reason"} out of a model response, tolerating code fences
    or chatter around the JSON."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError(f"no JSON in response: {text[:200]!r}")
    data = json.loads(m.group(0))
    label = str(data.get("label", "")).strip().lower()
    if label not in db.LABELS:
        raise ValueError(f"bad label {label!r}")
    return label, str(data.get("reason", "")).strip()


def candidates(conn: sqlite3.Connection, model: str, limit: int | None = None) -> list[sqlite3.Row]:
    """Pending papers this model hasn't judged yet, in review-queue order."""
    rows = db.review_queue(conn, "pending", limit=limit or 1_000_000)
    judged = {r["paper_id"] for r in conn.execute(
        "SELECT DISTINCT paper_id FROM judgments WHERE judge = ?", (f"llm:{model}",))}
    return [r for r in rows if r["id"] not in judged]


def rejudge_candidates(conn: sqlite3.Connection, statuses: tuple[str, ...],
                       limit: int | None = None) -> list[sqlite3.Row]:
    """Papers whose current verdict came from an LLM (never judged by a human),
    in the given statuses, in review-queue order."""
    rows = db.review_queue(conn, statuses, limit=1_000_000)
    llm = {r[0] for r in conn.execute("SELECT DISTINCT paper_id FROM judgments WHERE judge LIKE 'llm:%'")}
    human = {r[0] for r in conn.execute("SELECT DISTINCT paper_id FROM judgments WHERE judge = 'human'")}
    out = [r for r in rows if r["id"] in llm and r["id"] not in human]
    return out[:limit] if limit else out


# ------------------------------------------------------------------ cost estimate

@dataclass
class Estimate:
    papers: int
    input_tokens: int
    output_tokens: int
    cost: float | None  # None = model not in LiteLLM's price table


def estimate(conn: sqlite3.Connection, rows, model: str, system: str) -> Estimate:
    import litellm

    input_tokens = 0
    for r in rows:
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": paper_message(conn, r)}]
        try:
            input_tokens += litellm.token_counter(model=model, messages=msgs)
        except Exception:
            input_tokens += sum(len(m["content"]) for m in msgs) // 4
    output_tokens = EST_OUTPUT_TOKENS * len(rows)
    prices = litellm.model_cost.get(model) or litellm.model_cost.get(model.split("/", 1)[-1])
    cost = None
    if prices and prices.get("input_cost_per_token") is not None:
        cost = (input_tokens * prices["input_cost_per_token"]
                + output_tokens * (prices.get("output_cost_per_token") or 0))
    return Estimate(len(rows), input_tokens, output_tokens, cost)


# ------------------------------------------------------------------ run

def judge_one(model: str, system: str, user: str, completion=None) -> tuple[str, str, float]:
    import litellm

    completion = completion or litellm.completion
    resp = completion(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=MAX_TOKENS,
    )
    label, reason = parse_verdict(resp.choices[0].message.content)
    try:
        cost = float(litellm.completion_cost(completion_response=resp) or 0.0)
    except Exception:
        cost = 0.0
    return label, reason, cost


def run(conn: sqlite3.Connection, rows, model: str, system: str, mode: str = "hybrid",
        concurrency: int = 4, completion=None, max_cost: float | None = None,
        on_verdict: Callable[[Verdict, int, int], None] | None = None,
        on_error: Callable[[str, Exception], None] | None = None) -> TriageResult:
    """Judge `rows` in parallel; all DB writes happen on this thread.

    Requests are handed out one at a time (at most `concurrency` in flight), and
    with max_cost no new request starts once spending reaches it. Requests already
    in flight still finish and are recorded, so it can overshoot by at most
    `concurrency - 1` requests."""
    from concurrent.futures import FIRST_COMPLETED, wait

    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    result = TriageResult()
    judge_name = f"llm:{model}"
    queue = list(rows)
    inflight: dict = {}

    def budget_left() -> bool:
        return max_cost is None or result.cost < max_cost

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        def fill():
            while queue and len(inflight) < max(1, concurrency) and budget_left():
                r = queue.pop(0)
                inflight[pool.submit(judge_one, model, system, paper_message(conn, r), completion)] = r["id"]

        try:
            fill()
            while inflight:
                done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                for fut in done:
                    pid = inflight.pop(fut)
                    try:
                        label, reason, cost = fut.result()
                    except Exception as e:  # one bad response shouldn't stop the run
                        if _is_fatal(e):
                            raise
                        result.failures.append((pid, str(e)))
                        if on_error:
                            on_error(pid, e)
                        continue
                    if mode == "auto" and label == "unsure":
                        label, reason = "irrelevant", f"[unsure → irrelevant in auto mode] {reason}"
                    db.judge(conn, pid, label, judge_name=judge_name, reason=reason, cost=cost)
                    v = Verdict(pid, label, reason, cost)
                    result.verdicts.append(v)
                    if on_verdict:
                        on_verdict(v, len(result.verdicts) + len(result.failures), len(rows))
                fill()
            if queue and not budget_left():
                result.stopped_for_budget = True
        except BaseException:
            queue.clear()
            for f in inflight:
                f.cancel()
            raise
    return result


def _is_fatal(e: Exception) -> bool:
    """Errors that will hit every request (bad key, unknown model): stop early."""
    name = type(e).__name__
    return name in {"AuthenticationError", "NotFoundError", "PermissionDeniedError",
                    "BadRequestError", "APIConnectionError"} and "JSON" not in str(e)
