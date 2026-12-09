"""Command-line entry point."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from . import crawler, db, dedup

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="Crawl the citation graph out from seed papers, reviewing relevance as you go.")
console = Console()

DbOpt = Annotated[Path, typer.Option("--db", envvar="CITECRAWL_DB",
                                     help="Project database file.")]
DEFAULT_DB = Path("citecrawl.db")


def open_db(path: Path, must_exist: bool = True):
    if must_exist and not path.exists():
        console.print(f"[red]No project database at {path}.[/red] Run [b]citecrawl init {path}[/b] first.")
        raise typer.Exit(1)
    return db.connect(path)


def _expansion_summary(e, openalex: bool = True) -> str:
    notes = []
    if e.refs_elided:
        notes.append("publisher withholds refs from S2")
    if e.refs_unresolved:
        notes.append(f"{e.refs_unresolved} refs unmatched in S2")
    if e.refs_recovered:
        notes.append(f"[green]+{e.refs_recovered} via OpenAlex[/green]")
    elif (e.refs_elided or e.refs_unresolved) and openalex:
        notes.append("OpenAlex found nothing extra")
    if getattr(e, "refs_title_matched", 0):
        notes.append(f"[green]+{e.refs_title_matched} via ePrint titles[/green]")
    if getattr(e, "refs_eprint_stubs", 0):
        notes.append(f"[green]+{e.refs_eprint_stubs} ePrint-only (not on S2; can't be crawled)[/green]")
    note = f" [yellow]({'; '.join(notes)})[/yellow]" if notes else ""
    msg = f"{e.references} refs{note}, {e.citations} citers → {e.new_pending} new to review"
    if e.deferred:
        msg += f" ([yellow]{e.deferred} deferred by --max-citations[/yellow])"
    return msg


LABEL_COLORS = {"relevant": "green", "irrelevant": "red", "unsure": "yellow"}


def _verdict_line(conn, v) -> str:
    """'[3815339f] relevant   Title…  reason' — the id prefix works with `relabel`."""
    title = (db.get_paper(conn, v.paper_id)["title"] or v.paper_id)[:70]
    c = LABEL_COLORS[v.label]
    return f"[dim]\\[{v.paper_id[:8]}][/dim] [{c}]{v.label:<10}[/{c}] {title}  [dim]{v.reason[:100]}[/dim]"


def _title_matcher(conn, src, log):
    """The project's title matcher if `init --include-eprint` turned it on, refreshing
    the ePrint listing first when it's over a week old."""
    if db.get_setting(conn, "include_eprint") != "1":
        return None
    from .sources import eprint
    if eprint.is_stale(conn):
        try:
            n = eprint.refresh(conn)
            log(f"[dim]Refreshed the ePrint title listing ({n:,} papers).[/dim]")
        except Exception as e:  # stale listing still works; don't block the crawl
            log(f"[yellow]Couldn't refresh the ePrint listing ({e}); using the stored copy.[/yellow]")
    return crawler.make_title_matcher(src, eprint.EprintIndex(conn))


def source(conn, on_wait=None):
    from .sources.semantic_scholar import SemanticScholar
    if not os.environ.get("S2_API_KEY"):
        console.print("[dim]No S2_API_KEY set; using the shared public rate limit (may be slow).[/dim]")
    return SemanticScholar(conn, on_wait=on_wait or (lambda msg: console.print(f"[yellow]⏳ {msg}[/yellow]")))


@app.command()
def init(path: Annotated[Path, typer.Argument()] = DEFAULT_DB,
         include_eprint: Annotated[bool, typer.Option("--include-eprint", help="Recover IACR ePrint papers that S2 lists without a link, by matching against the ePrint title listing (~7 MB download, one request). Can be run on an existing project.")] = False):
    """Create a new project database (or change settings on an existing one)."""
    existed = path.exists()
    conn = open_db(path, must_exist=False)
    if existed and not include_eprint:
        console.print(f"{path} already exists; leaving it as is.")
    elif not existed:
        console.print(f"Initialized [b]{path}[/b].")
    if include_eprint:
        from .sources import eprint
        console.print("Downloading the IACR ePrint title listing…")
        n = eprint.refresh(conn)
        db.set_setting(conn, "include_eprint", "1")
        console.print(f"ePrint recovery is on: {n:,} ePrint titles stored. "
                      "`crawl` and `auto` will use it automatically and refresh it weekly.")
    if not existed:
        nxt = "citecrawl seed <DOI|arXiv id|title> ..." if path == DEFAULT_DB else f"citecrawl seed --db {path} <DOI|arXiv id|title> ..."
        console.print(f"Next: [b]{nxt}[/b]")
    conn.close()


@app.command()
def seed(ids: Annotated[Optional[list[str]], typer.Argument(help="DOIs, arXiv ids, IACR ePrint ids (2021/370), S2 ids/URLs, or titles.")] = None,
         file: Annotated[Optional[Path], typer.Option("--file", "-f", help="File with one identifier per line.")] = None,
         db_path: DbOpt = DEFAULT_DB):
    """Add starter papers."""
    idents = list(ids or [])
    if file:
        idents += [l.strip() for l in file.read_text().splitlines() if l.strip() and not l.startswith("#")]
    if not idents:
        console.print("[red]Give at least one identifier or --file.[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    src = source(conn)
    from .sources import eprint
    eprint_ids = {i: eprint.parse_eprint_id(i) for i in idents}
    eprint_ids = {i: e for i, e in eprint_ids.items() if e}
    results: dict[str, object] = {}
    notes: dict[str, str] = {}
    if eprint_ids and db.get_setting(conn, "include_eprint") != "1":
        console.print("ePrint ids need ePrint support, which is off for this project. Turning it on downloads "
                      "the IACR ePrint title listing (~7 MB, one request) and also makes crawls recover ePrint "
                      "papers that Semantic Scholar lists without a link (same as `citecrawl init --include-eprint`).")
        if typer.confirm("Turn on ePrint support?", default=True):
            db.set_setting(conn, "include_eprint", "1")
        else:
            for ident in eprint_ids:
                results[ident] = None
                notes[ident] = "ePrint support is off"
            eprint_ids = {}
    if eprint_ids:
        if eprint.is_stale(conn):
            console.print("Downloading the IACR ePrint title listing…")
            n = eprint.refresh(conn)
            console.print(f"ePrint support is on: {n:,} ePrint titles stored.")
        by_eid = eprint.resolve_ids(conn, src, list(dict.fromkeys(eprint_ids.values())))
        for ident, eid in eprint_ids.items():
            paper = by_eid.get(eid)
            if paper is None and (stub := eprint.stub_for_id(conn, eid)) is not None:
                paper = stub
                console.print(f"[yellow]ePrint {eid} isn't on Semantic Scholar, so it's added as an ePrint-only "
                              "seed: its references and citations can't be crawled.[/yellow]")
            results[ident] = crawler._store_seed(conn, paper)
            if results[ident] is None:
                notes[ident] = f"no ePrint paper {eid} in the listing"
    others = [i for i in idents if i not in results and not eprint.parse_eprint_id(i)]
    if others:
        results.update(zip(others, crawler.add_seeds(conn, src, others)))
    failed = 0
    for ident in idents:
        p = results[ident]
        if p is None:
            failed += 1
            console.print(f"[red]✗ not found:[/red] {ident}" + (f" ({notes[ident]})" if ident in notes else ""))
        else:
            console.print(f"[green]✓[/green] {p.title} ({p.year})")
    if n := dedup.sweep(conn):
        console.print(f"Hid {n} duplicate record(s) of already-decided papers.")
    raise typer.Exit(1 if failed else 0)


@app.command()
def crawl(max_depth: Annotated[Optional[int], typer.Option(help="Don't expand papers this many hops from a seed.")] = None,
          max_citations: Annotated[Optional[int], typer.Option(help="Keep at most N citing papers per paper (rest deferred).")] = 500,
          include_deferred: Annotated[bool, typer.Option(help="Move all deferred papers into the review queue.")] = False,
          notify: Annotated[bool, typer.Option(help="Desktop notification + bell when a crawl longer than 10s finishes.")] = True,
          refetch_refs: Annotated[bool, typer.Option(help="Re-check reference lists of papers already crawled (e.g. to pick up the OpenAlex fallback).")] = False,
          openalex: Annotated[bool, typer.Option(help="Use OpenAlex to fill in references Semantic Scholar is missing.")] = True,
          db_path: DbOpt = DEFAULT_DB):
    """Fetch references and citations for every seed/relevant paper not yet expanded."""
    conn = open_db(db_path)
    if include_deferred:
        n = crawler.promote_deferred(conn)
        console.print(f"Moved {n} deferred papers to pending.")
    todo = db.to_expand(conn, max_depth, include_expanded=refetch_refs)
    if not todo:
        console.print("Nothing to expand. Review pending papers with [b]citecrawl review[/b].")
        _print_status(conn, db_path)
        return
    src = source(conn)

    def progress(i, total, row):
        p = db.get_paper(conn, row["paper_id"])
        console.print(f"[{i + 1}/{total}] expanding [b]{(p['title'] or row['paper_id'])[:90]}[/b]")

    from .notify import notify as send_notification
    from .sources.semantic_scholar import S2Error
    started = time.monotonic()
    try:
        fallback = None
        if openalex:
            from .sources.openalex import OpenAlex
            fallback = crawler.make_ref_fallback(src, OpenAlex(conn))
        result = crawler.crawl(conn, src, max_depth, max_citations, on_progress=progress,
                               ref_fallback=fallback, refetch=refetch_refs,
                               title_matcher=_title_matcher(conn, src, console.print))
    except S2Error:
        if notify and time.monotonic() - started > 10:
            send_notification("citecrawl: crawl stopped", "Semantic Scholar error; see the terminal.")
        raise
    dups = dedup.sweep(conn)
    for e in result.expanded:
        console.print("    " + _expansion_summary(e, openalex))
    if dups:
        console.print(f"Hid {dups} duplicate record(s) of already-decided papers (e.g. preprints).")
    pending = db.status_counts(conn)["pending"]
    console.print(f"\n[b]{pending}[/b] papers to review "
                  f"({src.requests_made} API requests). Next: [b]citecrawl review[/b]")
    if notify and time.monotonic() - started > 10:
        send_notification("citecrawl: crawl finished", f"{pending} papers ready to review")


@app.command()
def review(db_path: DbOpt = DEFAULT_DB):
    """Open the terminal review UI."""
    from .review.tui import run_review
    conn = open_db(db_path)
    dedup.sweep(conn)
    n = run_review(conn)
    console.print(f"Labelled {n} papers.")
    _print_status(conn, db_path)


def _ago(ts: str | None) -> str:
    if not ts:
        return "never"
    from datetime import datetime, timezone
    secs = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds()
    for unit, n in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= n:
            k = int(secs // n)
            return f"{k} {unit}{'s' if k != 1 else ''} ago"
    return "just now"


def _print_status(conn, path: Path | None = None):
    c = db.status_counts(conn)
    t = Table(title=f"Papers by status{f' — {path.name}' if path else ''}")
    t.add_column("status")
    t.add_column("count", justify="right")
    t.add_column("meaning", style="dim")
    meaning = {
        "seed": "your starter papers",
        "pending": "waiting for your review",
        "relevant": "marked relevant (by you or the LLM)",
        "irrelevant": "marked not relevant (by you or the LLM)",
        "unsure": "LLM unsure; waiting for your review",
        "deferred": "cut by --max-citations (not queued)",
        "duplicate": "merged into another record of the same paper (hidden)",
    }
    shown = [s for s in db.STATUSES if c[s] or s in ("seed", "pending", "relevant", "irrelevant")]
    for i, s in enumerate(shown):
        t.add_row(s, str(c[s]), meaning[s], end_section=(i == len(shown) - 1))
    t.add_row("to crawl", str(len(db.to_expand(conn))),
              "seed/relevant papers whose refs & citations aren't fetched yet")
    console.print(t)

    last_crawl = conn.execute("SELECT MAX(expanded_at) t FROM paper_state").fetchone()["t"]
    last_review = conn.execute(
        "SELECT MAX(created_at) t FROM judgments WHERE judge = 'human'").fetchone()["t"]
    extra = ""
    if db.get_setting(conn, "include_eprint") == "1":
        from .sources import eprint
        extra = f" · ePrint listing: {eprint.count(conn):,} titles, updated {_ago(db.get_setting(conn, 'eprint_fetched_at'))}"
    console.print(f"[dim]Last crawl: {_ago(last_crawl)} · last review: {_ago(last_review)}{extra}[/dim]\n")

    unexpanded = len(db.to_expand(conn))
    steps = []
    if c["seed"] == 0:
        steps.append("Add starter papers: [b]citecrawl seed <DOI | arXiv id | title> ...[/b]")
    if c["pending"] and db.get_setting(conn, "topic"):
        steps.append(f"Let an LLM pre-judge {c['pending']} pending papers: [b]citecrawl triage[/b] "
                     "(optional)")
    if c["pending"] or c["unsure"]:
        parts = [f"{c['pending']} pending"] if c["pending"] else []
        if c["unsure"]:
            parts.append(f"{c['unsure']} {'papers ' if not parts else ''}the LLM was unsure about")
        steps.append(f"Review {' + '.join(parts)}: [b]citecrawl review[/b]")
    if unexpanded:
        steps.append(f"Fetch citations for {unexpanded} seed/relevant papers not yet expanded: "
                     "[b]citecrawl crawl[/b]")
    if steps:
        console.print("[b]Next:[/b]")
        for i, step in enumerate(steps, 1):
            console.print(f"  {i}. {step}")
    else:
        console.print("[green]Done:[/green] nothing pending and every relevant paper has been expanded.")
        if c["deferred"]:
            console.print(f"  {c['deferred']} citing papers were deferred by --max-citations; "
                          "to review them too: [b]citecrawl crawl --include-deferred[/b]")


@app.command()
def status(db_path: DbOpt = DEFAULT_DB):
    """Show counts and what to do next."""
    _print_status(open_db(db_path), db_path)


def _budget_line(conn) -> str:
    """'$3.40 of $20.00 project budget spent' (or just the spend when no budget)."""
    spent, budget = db.llm_spend(conn), db.project_budget(conn)
    if budget is None:
        return f"${spent:.2f} spent so far (no project budget set; `citecrawl llm-setup --budget N`)"
    return f"${spent:.2f} of ${budget:.2f} project budget spent (${max(budget - spent, 0):.2f} left)"


def _budget_stop_message(conn, run_spent: float, run_budget: float | None) -> str:
    left = _project_remaining(conn)
    if left is not None and (run_budget is None or left <= run_budget - run_spent):
        return (f"Project budget used up (${db.llm_spend(conn):.2f} spent). "
                "Raise it with `citecrawl llm-setup --budget N`.")
    return f"This run spent ${run_spent:.2f}. Rerun (or use a larger --budget) to continue."


def _project_remaining(conn) -> float | None:
    budget = db.project_budget(conn)
    return None if budget is None else budget - db.llm_spend(conn)


@app.command("llm-setup")
def llm_setup(topic: Annotated[Optional[str], typer.Option(help="Description of your research topic; a few sentences on what is and isn't relevant works best.")] = None,
              topic_file: Annotated[Optional[Path], typer.Option(help="Read the topic description from a file.")] = None,
              budget: Annotated[Optional[float], typer.Option(help="Total LLM spending cap for this project, in dollars, across all triage/auto runs. 0 removes it.")] = None,
              model: Annotated[Optional[str], typer.Option(help="Default LiteLLM model, e.g. anthropic/claude-opus-5-5, anthropic/claude-haiku-5-5, openai/gpt-5, ollama/llama3.1.")] = None,
              db_path: DbOpt = DEFAULT_DB):
    """Set up LLM triage: research topic, total budget, and default model.

    With no options, asks for each one (press Enter to keep the current value)."""
    from . import triage as tr
    conn = open_db(db_path)
    if topic_file:
        topic = topic_file.read_text()
    current = {"topic": db.get_setting(conn, "topic"), "budget": db.project_budget(conn),
               "model": db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL}
    if topic is None and budget is None and model is None:  # interactive
        if current["topic"]:
            console.print(f"[b]Current topic:[/b] {current['topic']}")
        topic = typer.prompt("Research topic (what is and isn't relevant)",
                             default=current["topic"] or "", show_default=False).strip() or current["topic"]
        b = typer.prompt("Total LLM budget for this project in dollars (0 = no cap)",
                         default=f"{current['budget']:.2f}" if current["budget"] is not None else "0")
        budget = float(b)
        model = typer.prompt("Default model", default=current["model"])
    if topic is not None and topic.strip():
        db.set_setting(conn, "topic", topic.strip())
    if budget is not None:
        if budget < 0:
            console.print("[red]Budget can't be negative.[/red]")
            raise typer.Exit(1)
        db.set_setting(conn, "llm_budget", None if budget == 0 else str(budget))
    if model:
        db.set_setting(conn, "llm_model", model)

    t = Table(show_header=False, box=None, padding=(0, 2))
    t.add_column(style="b")
    t.add_column(overflow="fold")
    t.add_row("Topic", db.get_setting(conn, "topic") or "[yellow]not set[/yellow]")
    t.add_row("Model", db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL)
    t.add_row("Budget", _budget_line(conn))
    console.print(t)
    if not db.get_setting(conn, "topic"):
        console.print("[yellow]Set a topic before running triage or auto.[/yellow]")


def _run_triage(conn, rows, model: str, topic_text: str, mode: str, concurrency: int, yes: bool,
                what: str = "triage") -> None:
    """Shared by triage and rejudge: estimate, budget check, confirm, run, summarize."""
    from . import triage as tr
    system = tr.build_system_prompt(conn, topic_text)
    est = tr.estimate(conn, rows, model, system)
    cost = f"~${est.cost:.2f}" if est.cost is not None else "unknown (model not in LiteLLM's price table)"
    if est.cost == 0:
        cost = "$0 (local/free model)"
    console.print(f"Model [b]{model}[/b], mode [b]{mode}[/b]: {est.papers} papers, "
                  f"~{est.input_tokens:,} input + ~{est.output_tokens:,} output tokens → estimated cost [b]{cost}[/b]")
    console.print("[dim]Output is estimated at ~%d tokens/paper; models that reason before answering "
                  "may use more.[/dim]" % tr.EST_OUTPUT_TOKENS)
    console.print(f"Budget: {_budget_line(conn)}")
    remaining = _project_remaining(conn)
    if remaining is not None and remaining <= 0:
        console.print("[red]The project budget is used up.[/red] Raise it with "
                      "[b]citecrawl llm-setup --budget N[/b].")
        raise typer.Exit(1)
    if not yes and not typer.confirm("Proceed?", default=True):
        raise typer.Exit(0)

    colors = LABEL_COLORS

    def show(v, i, n):
        console.print(f"[{i}/{n}] " + _verdict_line(conn, v))

    def err(pid, e):
        console.print(f"[red]✗[/red] {pid}: {str(e)[:150]}")

    started = time.monotonic()
    try:
        result = tr.run(conn, rows, model, system, mode, concurrency, on_verdict=show, on_error=err,
                        max_cost=remaining if est.cost is not None else None)
    except KeyboardInterrupt:
        console.print("\n[yellow]Stopped. Verdicts so far are saved; rerun to continue.[/yellow]")
        raise typer.Exit(130)
    except Exception as e:
        console.print(f"[red]LLM error ({type(e).__name__}):[/red] {str(e)[:500]}")
        raise typer.Exit(2)
    counts = {k: sum(v.label == k for v in result.verdicts) for k in colors}
    console.print(f"\n[b]{counts['relevant']}[/b] relevant, [b]{counts['irrelevant']}[/b] irrelevant, "
                  f"[b]{counts['unsure']}[/b] unsure"
                  + (f", [red]{len(result.failures)} failed[/red] (still pending; rerun to retry)" if result.failures else "")
                  + (f" · actual cost ${result.cost:.2f}" if result.cost else ""))
    if result.stopped_for_budget:
        console.print("[yellow]Stopped: the project budget is used up.[/yellow] Raise it with "
                      "[b]citecrawl llm-setup --budget N[/b].")
    dedup.sweep(conn)
    if time.monotonic() - started > 10:
        from .notify import notify as send_notification
        send_notification(f"citecrawl: {what} finished",
                          f"{counts['relevant']} relevant, {counts['unsure']} unsure")


@app.command()
def triage(model: Annotated[Optional[str], typer.Option(help="Any LiteLLM model string, e.g. anthropic/claude-opus-5-5, openai/gpt-5, ollama/llama3.1. Default: the one set with llm-setup.")] = None,
           mode: Annotated[str, typer.Option(help="hybrid: you review the papers the LLM is unsure about. auto: unsure counts as irrelevant.")] = "hybrid",
           limit: Annotated[Optional[int], typer.Option(help="Judge at most N papers (in review-queue order).")] = None,
           concurrency: Annotated[int, typer.Option(help="Parallel LLM requests.")] = 4,
           yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the cost confirmation.")] = False,
           db_path: DbOpt = DEFAULT_DB):
    """Have an LLM judge pending papers as relevant / irrelevant / unsure."""
    from . import triage as tr

    if mode not in tr.MODES:
        console.print(f"[red]--mode must be one of: {', '.join(tr.MODES)}[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    topic_text = db.get_setting(conn, "topic")
    if not topic_text:
        console.print("[red]Set a topic description first:[/red] [b]citecrawl llm-setup[/b] "
                      "(a few sentences on what counts as relevant works best).")
        raise typer.Exit(1)
    model = model or db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL
    rows = tr.candidates(conn, model, limit)
    if not rows:
        console.print(f"No pending papers left for {model} to judge.")
        _print_status(conn, db_path)
        return
    _run_triage(conn, rows, model, topic_text, mode, concurrency, yes)
    _print_status(conn, db_path)


@app.command()
def rejudge(all_: Annotated[bool, typer.Option("--all", help="Re-judge every LLM verdict (relevant, irrelevant and unsure), not just unsure ones.")] = False,
            model: Annotated[Optional[str], typer.Option(help="Model for this run (default: the one set with llm-setup).")] = None,
            mode: Annotated[str, typer.Option(help="hybrid: unsure papers wait for you. auto: unsure counts as irrelevant.")] = "hybrid",
            limit: Annotated[Optional[int], typer.Option(help="Re-judge at most N papers (in review-queue order).")] = None,
            concurrency: Annotated[int, typer.Option(help="Parallel LLM requests.")] = 4,
            yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the cost confirmation.")] = False,
            db_path: DbOpt = DEFAULT_DB):
    """Have the LLM judge again papers it already judged, e.g. after you improve the topic.

    By default only papers it marked unsure; --all includes its relevant/irrelevant
    verdicts too. Papers you've judged yourself are never sent. The new verdict
    replaces the old one (which stays in the history)."""
    from . import triage as tr

    if mode not in tr.MODES:
        console.print(f"[red]--mode must be one of: {', '.join(tr.MODES)}[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    topic_text = db.get_setting(conn, "topic")
    if not topic_text:
        console.print("[red]Set a topic description first:[/red] [b]citecrawl llm-setup[/b]")
        raise typer.Exit(1)
    model = model or db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL
    statuses = ("relevant", "irrelevant", "unsure") if all_ else ("unsure",)
    rows = tr.rejudge_candidates(conn, statuses, limit)
    if not rows:
        console.print("Nothing to re-judge: no " + ("LLM verdicts" if all_ else "papers the LLM marked unsure")
                      + " that you haven't judged yourself.")
        return
    console.print(f"Re-judging {len(rows)} paper(s) the LLM marked {' / '.join(statuses)}, "
                  "with the current topic:")
    console.print(f"[dim]{topic_text}[/dim]\n")
    _run_triage(conn, rows, model, topic_text, mode, concurrency, yes, what="rejudge")
    _print_status(conn, db_path)


@app.command()
def auto(model: Annotated[Optional[str], typer.Option(help="LiteLLM model string (default: the last one used, else anthropic/claude-opus-5-5).")] = None,
         mode: Annotated[str, typer.Option(help="Triage mode. hybrid: unsure papers wait for you. auto: unsure counts as irrelevant.")] = "hybrid",
         budget: Annotated[Optional[float], typer.Option(help="Optional extra cap: stop once this run's LLM spending reaches this many dollars. The project budget from llm-setup always applies.")] = None,
         max_citations: Annotated[Optional[int], typer.Option(help="Keep at most N citing papers per paper (rest deferred).")] = 500,
         max_depth: Annotated[Optional[int], typer.Option(help="Don't expand papers this many hops from a seed.")] = None,
         openalex: Annotated[bool, typer.Option(help="Use OpenAlex to fill in references Semantic Scholar is missing.")] = True,
         concurrency: Annotated[int, typer.Option(help="Parallel LLM requests.")] = 4,
         yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the settings confirmation.")] = False,
         notify: Annotated[bool, typer.Option(help="Ping when the run stops.")] = True,
         db_path: DbOpt = DEFAULT_DB):
    """Loop crawl → LLM triage → crawl … until only human review is left (or the budget runs out)."""
    from datetime import datetime

    from . import triage as tr
    from .notify import notify as send_notification
    from .sources.semantic_scholar import S2Error

    if mode not in tr.MODES:
        console.print(f"[red]--mode must be one of: {', '.join(tr.MODES)}[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    topic_text = db.get_setting(conn, "topic")
    if not topic_text:
        console.print("[red]Set a topic first:[/red] [b]citecrawl llm-setup[/b]")
        raise typer.Exit(1)
    if db.status_counts(conn)["seed"] == 0:
        console.print("[red]No seed papers yet:[/red] [b]citecrawl seed <DOI | arXiv id | title> ...[/b]")
        raise typer.Exit(1)
    model = model or db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL

    # ---------------------------------------------------------------- preflight
    system = tr.build_system_prompt(conn, topic_text)
    pending_now = tr.candidates(conn, model)
    est = tr.estimate(conn, pending_now, model, system) if pending_now else None
    to_crawl_now = len(db.to_expand(conn, max_depth))
    priced = tr.estimate(conn, [], model, system).cost is not None
    t = Table(show_header=False, box=None, padding=(0, 2))
    t.add_column(style="b")
    t.add_column(overflow="fold")
    t.add_row("Topic", topic_text)
    t.add_row("Model", model)
    t.add_row("Triage mode", "hybrid — unsure papers wait for your review" if mode == "hybrid"
              else "auto — unsure counts as irrelevant")
    budget_text = _budget_line(conn) + (f" · this run: at most ${budget:.2f}" if budget is not None else "")
    if db.project_budget(conn) is None and budget is None:
        budget_text += "  [yellow]Nothing limits spending: set one with `citecrawl llm-setup --budget N`.[/yellow]"
    if not priced:
        budget_text += ("  [yellow](model isn't in LiteLLM's price table: spending can't be tracked, "
                        "so budgets won't stop the run)[/yellow]")
    t.add_row("Budget", budget_text)
    t.add_row("Crawl", f"max {max_citations} citers/paper · depth {'unlimited' if max_depth is None else max_depth} · "
              f"OpenAlex fallback {'on' if openalex else 'off'} · "
              f"ePrint recovery {'on' if db.get_setting(conn, 'include_eprint') == '1' else 'off'} · "
              f"S2 API key {'set' if os.environ.get('S2_API_KEY') else '[yellow]not set (slow)[/yellow]'}")
    now_line = f"{to_crawl_now} papers to crawl, {len(pending_now)} pending papers to triage"
    if est is not None and est.cost is not None:
        now_line += f" (~${est.cost:.2f} for those; each round adds more)"
    t.add_row("Right now", now_line)
    t.add_row("Database", str(db_path))
    console.print(t)
    console.print("[dim]Review in parallel with `citecrawl review` in another terminal; "
                  "your verdicts override the LLM's. Ctrl-C stops safely.[/dim]")
    if not yes and not typer.confirm("Start?", default=False):
        raise typer.Exit(0)

    # ---------------------------------------------------------------- loop
    round_no = 0
    spent = 0.0
    totals = {"expanded": 0, "relevant": 0, "irrelevant": 0, "unsure": 0}
    failures: dict[str, int] = {}

    def log(msg: str) -> None:
        console.print(f"[dim]{datetime.now():%H:%M:%S}[/dim] [cyan]r{round_no}[/cyan] {msg}")

    def finish(title: str, message: str, code: int = 0) -> None:
        c = db.status_counts(conn)
        console.print()
        log(f"[b]{title}[/b] after {round_no} round(s): crawled {totals['expanded']} papers; LLM marked "
            f"{totals['relevant']} relevant, {totals['irrelevant']} irrelevant, {totals['unsure']} unsure; "
            f"spent ${spent:.2f} this run. Project: {_budget_line(conn)}.")
        if title != "done":
            log(message)
        waiting = c["pending"] + c["unsure"]
        if waiting:
            log(f"{waiting} papers are waiting for your review → [b]citecrawl review[/b]")
        if notify:
            send_notification(f"citecrawl: {title}", message)
        _print_status(conn, db_path)
        raise typer.Exit(code)

    src = source(conn, on_wait=lambda msg: log(f"[yellow]⏳ {msg}[/yellow]"))
    fallback = None
    if openalex:
        from .sources.openalex import OpenAlex
        fallback = crawler.make_ref_fallback(src, OpenAlex(conn))

    title_matcher = _title_matcher(conn, src, log)

    try:
        while True:
            round_no += 1
            # -- crawl
            todo = db.to_expand(conn, max_depth)
            if todo:
                log(f"[b]crawling {len(todo)} paper(s)[/b]")

                def progress(i, total, row):
                    p = db.get_paper(conn, row["paper_id"])
                    log(f"crawl {i + 1}/{total} · {(p['title'] or row['paper_id'])[:80]}")

                def expanded(e):
                    log("    " + _expansion_summary(e, openalex))

                result = crawler.crawl(conn, src, max_depth, max_citations, on_progress=progress,
                                       ref_fallback=fallback, on_expanded=expanded,
                                       title_matcher=title_matcher)
                totals["expanded"] += len(result.expanded)
                if n := dedup.sweep(conn):
                    log(f"hid {n} duplicate record(s)")

            # -- triage
            rows = [r for r in tr.candidates(conn, model) if failures.get(r["id"], 0) < 2]
            if not todo and not rows:
                finish("done", "Nothing left for auto mode; the rest is up to you.")
            if rows:
                limits = [x for x in (None if budget is None else budget - spent, _project_remaining(conn))
                          if x is not None]
                remaining = min(limits) if limits else None
                if priced and remaining is not None and remaining <= 0:
                    finish("budget reached", _budget_stop_message(conn, spent, budget))
                e = tr.estimate(conn, rows, model, system)
                log(f"[b]triaging {len(rows)} paper(s)[/b]"
                    + (f" (est. ${e.cost:.2f}" + (f"; ${remaining:.2f} of budget left)" if remaining is not None else ")")
                       if e.cost is not None else ""))

                def show(v, i, n):
                    log(f"triage {i}/{n} " + _verdict_line(conn, v))

                def err(pid, ex):
                    failures[pid] = failures.get(pid, 0) + 1
                    log(f"[red]✗ {pid[:8]}: {str(ex)[:120]}[/red]")

                res = tr.run(conn, rows, model, system, mode, concurrency, on_verdict=show, on_error=err,
                             max_cost=remaining if priced and remaining is not None else None)
                spent += res.cost
                for v in res.verdicts:
                    totals[v.label] += 1
                dedup.sweep(conn)
                c = db.status_counts(conn)
                log(f"round {round_no} done · spent ${spent:.2f} this run · project {_budget_line(conn)} · "
                    f"{c['relevant'] + c['seed']} relevant, {c['irrelevant']} irrelevant, "
                    f"{c['pending'] + c['unsure']} waiting for you, {len(db.to_expand(conn, max_depth))} to crawl next")
                if res.stopped_for_budget:
                    finish("budget reached", _budget_stop_message(conn, spent, budget))
    except KeyboardInterrupt:
        console.print()
        log("[yellow]Stopped by you. Everything so far is saved; run `citecrawl auto` again to continue.[/yellow]")
        raise typer.Exit(130)
    except S2Error as ex:
        log(f"[red]Semantic Scholar error:[/red] {ex}")
        finish("stopped on an error", "Semantic Scholar error; see the terminal.", 2)
    except typer.Exit:
        raise
    except Exception as ex:
        log(f"[red]LLM error ({type(ex).__name__}):[/red] {str(ex)[:500]}")
        finish("stopped on an error", "LLM error; see the terminal.", 2)


def _paper_lines(r, number: int, suggested: bool) -> str:
    from rich.markup import escape
    authors = json.loads(r["authors_json"]) if r["authors_json"] else []
    authors_s = escape(", ".join(authors[:4]) + (", et al." if len(authors) > 4 else "")) or "Unknown authors"
    where = escape(" · ".join(str(x) for x in (r["venue"], r["year"],
                                                f"doi {r['doi']}" if r["doi"] else None,
                                                f"{r['citation_count']} citations" if r["citation_count"] is not None else None)
                               if x))
    tag = "   [green]← suggested[/green]" if suggested else ""
    return (f"[b]{number}[/b]  [dim]\\[{r['id'][:8]}][/dim] {r['status']:<10} "
            f"[b]{escape(r['title'] or '(untitled)')}[/b]{tag}\n"
            f"   {authors_s}\n   {where}")


@app.command()
def duplicates(include_irrelevant: Annotated[bool, typer.Option("--include-irrelevant", help="Also check papers marked irrelevant.")] = False,
               db_path: DbOpt = DEFAULT_DB):
    """Go through suspected duplicate papers and merge the ones that are the same work.

    Checks seed, relevant, pending and unsure papers; --include-irrelevant adds the rest."""
    conn = open_db(db_path)
    pairs = dedup.find_suspects(conn, include_irrelevant)
    if not pairs:
        console.print("No suspected duplicates"
                      + ("." if include_irrelevant else " (among seed, relevant, pending and unsure papers; "
                         "--include-irrelevant checks irrelevant ones too)."))
        return
    console.print(f"{len(pairs)} suspected duplicate pair(s). Merging keeps one of the two records and folds "
                  "the other into it: the kept paper gets both versions' citations and the stronger verdict. "
                  "Merges can't be undone.\n")
    merged = 0
    for i, (a, b) in enumerate(pairs, 1):
        a, b = db.get_paper(conn, db.canonical(conn, a["id"])), db.get_paper(conn, db.canonical(conn, b["id"]))
        if a["id"] == b["id"]:
            continue  # already merged earlier in this session
        first, second = dedup.preferred(a, b)  # suggested record is number 1
        console.rule(f"{i}/{len(pairs)}")
        console.print(_paper_lines(first, 1, True) + "\n\n" + _paper_lines(second, 2, False))
        choice = ""
        while choice not in ("1", "2", "n", "l", "q"):
            choice = typer.prompt("\nSame paper? Keep [1] / keep [2] / [n] not the same paper / "
                                  "[l] decide later / [q] quit  (Enter = 1)", default="1",
                                  show_default=False).strip().lower()[:1]
        if choice == "q":
            break
        if choice == "l":
            continue
        if choice == "n":
            db.mark_not_duplicates(conn, first["id"], second["id"])
            continue
        keep, dup = (first, second) if choice == "1" else (second, first)
        kept = db.merge(conn, keep["id"], dup["id"])
        merged += 1
        console.print(f"[green]Merged.[/green] Kept {choice}, now {db.get_state(conn, kept)['status']}.")
    console.print(f"\nMerged {merged} pair(s).")


@app.command()
def relabel(paper: Annotated[str, typer.Argument(help="S2 id, DOI, arXiv id, or part of the title.")],
            label: Annotated[str, typer.Argument(help="relevant, irrelevant, or review (send it back to your review queue)")],
            db_path: DbOpt = DEFAULT_DB):
    """Change your verdict on a paper you've already reviewed (or that's still pending)."""
    if label not in ("relevant", "irrelevant", "review"):
        console.print("[red]Label must be 'relevant', 'irrelevant', or 'review'.[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    matches = db.find_papers(conn, paper)
    if not matches:
        console.print(f"[red]No paper in this project matches[/red] {paper!r}.")
        raise typer.Exit(1)
    if len(matches) > 1:
        console.print(f"{len(matches)} papers match {paper!r}; rerun with one of these ids:")
        t = Table()
        for col in ("id", "status", "year", "title"):
            t.add_column(col, overflow="fold")
        for m in matches:
            t.add_row(m["id"], m["status"], str(m["year"] or ""), m["title"] or "")
        console.print(t)
        raise typer.Exit(1)
    row = matches[0]
    if row["status"] == "seed":
        console.print("[yellow]That's a seed paper; seeds are always treated as relevant.[/yellow]")
        raise typer.Exit(1)
    old = row["status"]
    # 'review' = a human "unsure": back into the review queue, still beats the LLM
    stored = "unsure" if label == "review" else label
    if old == stored:
        console.print(f"Already {label}: {row['title']}")
        return
    db.judge(conn, row["id"], stored, reason="relabel")
    hidden = dedup.sweep(conn, [row["id"]])
    console.print(f"[b]{row['title']}[/b]\n  {old} → [b]{label}[/b]"
                  + ("  (it's back in your review queue)" if label == "review" else ""))
    if hidden:
        console.print(f"  Hid {hidden} duplicate record(s) of this paper.")
    if label == "relevant" and not row["expanded_at"]:
        console.print("  Its references and citations will be fetched on the next [b]citecrawl crawl[/b].")
    if label == "irrelevant" and row["expanded_at"]:
        console.print("  [dim]It was already crawled; papers found through it stay in the project "
                      "(already-judged ones keep their verdicts).[/dim]")


@app.command()
def export(output: Annotated[Optional[Path], typer.Option("--output", "-o", help="File to write (default: stdout).")] = None,
           status_: Annotated[Optional[list[str]], typer.Option("--status", help="Statuses to include (repeatable). Default: seed + relevant.")] = None,
           db_path: DbOpt = DEFAULT_DB):
    """Export papers as CSV (default: your seed and relevant papers)."""
    from .export import fetch, to_csv
    statuses = tuple(status_ or ("seed", "relevant"))
    bad = [x for x in statuses if x not in db.STATUSES]
    if bad:
        console.print(f"[red]Unknown status {bad[0]!r}.[/red] Choose from: {', '.join(db.STATUSES)}")
        raise typer.Exit(1)
    rows = fetch(open_db(db_path), statuses)
    text = to_csv(rows)
    if output:
        output.write_text(text)
        console.print(f"Wrote {len(rows)} papers to [b]{output}[/b]")
    else:
        typer.echo(text, nl=False)


@app.command()
def sql(query: Annotated[Optional[str], typer.Argument(help="SQL to run (read-only).")] = None,
        file: Annotated[Optional[Path], typer.Option("--file", "-f", help="Read the query from a file.")] = None,
        fmt: Annotated[str, typer.Option("--format", help="table, csv, or json.")] = "table",
        db_path: DbOpt = DEFAULT_DB):
    """Run a read-only SQL query. Views: v_papers, v_relevant, v_frontier, v_relevant_links."""
    import csv
    import json
    import sqlite3
    import sys

    if file:
        query = file.read_text()
    if not query:
        console.print("[red]Give a query or --file.[/red] Example: "
                      "[b]citecrawl sql \"SELECT title, year FROM v_relevant ORDER BY year\"[/b]")
        raise typer.Exit(1)
    if fmt not in ("table", "csv", "json"):
        console.print("[red]--format must be table, csv, or json.[/red]")
        raise typer.Exit(1)
    conn = open_db(db_path)
    conn.execute("PRAGMA query_only = ON")
    try:
        cur = conn.execute(query)
        rows = cur.fetchall()
    except sqlite3.Error as e:
        console.print(f"[red]SQL error:[/red] {e}")
        raise typer.Exit(1)
    cols = [d[0] for d in cur.description or []]
    if fmt == "csv":
        w = csv.writer(sys.stdout)
        w.writerow(cols)
        w.writerows([tuple(r) for r in rows])
    elif fmt == "json":
        typer.echo(json.dumps([dict(zip(cols, r)) for r in rows], indent=2, ensure_ascii=False))
    else:
        t = Table(show_lines=False)
        for c in cols:
            t.add_column(c, overflow="fold", max_width=80)
        for r in rows:
            t.add_row(*("" if v is None else str(v) for v in r))
        console.print(t)
        console.print(f"[dim]{len(rows)} row{'s' if len(rows) != 1 else ''}[/dim]")


@app.command()
def graph(output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write a standalone HTML file instead of starting the local server (for sharing).")] = None,
          hub_min: Annotated[int, typer.Option(help="Show non-relevant papers cited by at least this many relevant papers as hubs.")] = 3,
          port: Annotated[int, typer.Option(help="Port for the local server (default: any free port).")] = 0,
          open_browser: Annotated[bool, typer.Option("--open/--no-open", help="Open the page in your browser.")] = True,
          db_path: DbOpt = DEFAULT_DB):
    """Explore the citation graph in your browser: important papers and clusters of related work."""
    from .web import server
    conn = open_db(db_path)
    if output:
        output.write_text(server.standalone_graph_html(conn, hub_min), encoding="utf-8")
        console.print(f"Wrote [b]{output}[/b]. It opens in any browser (it loads Cytoscape.js from cdnjs).")
        if open_browser:
            import webbrowser
            webbrowser.open(output.resolve().as_uri())
        return
    conn.close()

    def ready(url):
        console.print(f"Graph explorer at [b]{url}[/b] (only reachable from this computer). "
                      "Refresh the page to pick up new verdicts. Ctrl-C to stop.")
    try:
        server.serve(db_path, hub_min, port, open_browser, on_ready=ready)
    except KeyboardInterrupt:
        console.print("\nStopped.")


def main():
    from .sources.semantic_scholar import S2Error
    try:
        app()
    except S2Error as e:
        console.print(f"[red]Error:[/red] {e}")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
