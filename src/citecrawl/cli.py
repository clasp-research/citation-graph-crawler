"""Command-line entry point."""
from __future__ import annotations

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


def source(conn):
    from .sources.semantic_scholar import SemanticScholar
    if not os.environ.get("S2_API_KEY"):
        console.print("[dim]No S2_API_KEY set; using the shared public rate limit (may be slow).[/dim]")
    return SemanticScholar(conn, on_wait=lambda msg: console.print(f"[yellow]⏳ {msg}[/yellow]"))


@app.command()
def init(path: Annotated[Path, typer.Argument()] = DEFAULT_DB):
    """Create a new project database."""
    if path.exists():
        console.print(f"{path} already exists; leaving it as is.")
    open_db(path, must_exist=False).close()
    console.print(f"Initialized [b]{path}[/b]. Next: [b]citecrawl --db {path} seed <DOI|arXiv id|title> ...[/b]"
                  if path != DEFAULT_DB else f"Initialized [b]{path}[/b]. Next: [b]citecrawl seed <DOI|arXiv id|title> ...[/b]")


@app.command()
def seed(ids: Annotated[Optional[list[str]], typer.Argument(help="DOIs, arXiv ids, S2 ids/URLs, or titles.")] = None,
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
    failed = 0
    for ident, p in zip(idents, crawler.add_seeds(conn, src, idents)):
        if p is None:
            failed += 1
            console.print(f"[red]✗ not found:[/red] {ident}")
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
                               ref_fallback=fallback, refetch=refetch_refs)
    except S2Error:
        if notify and time.monotonic() - started > 10:
            send_notification("citecrawl: crawl stopped", "Semantic Scholar error; see the terminal.")
        raise
    dups = dedup.sweep(conn)
    for e in result.expanded:
        notes = []
        if e.refs_elided:
            notes.append("publisher withholds refs from S2")
        if e.refs_unresolved:
            notes.append(f"{e.refs_unresolved} refs unmatched in S2")
        if e.refs_recovered:
            notes.append(f"[green]+{e.refs_recovered} via OpenAlex[/green]")
        elif (e.refs_elided or e.refs_unresolved) and openalex:
            notes.append("OpenAlex found nothing extra")
        note = f" [yellow]({'; '.join(notes)})[/yellow]" if notes else ""
        msg = f"    {e.references} refs{note}, {e.citations} citers → {e.new_pending} new to review"
        if e.deferred:
            msg += f" ([yellow]{e.deferred} deferred by --max-citations[/yellow])"
        console.print(msg)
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
        "duplicate": "same DOI/arXiv id as a decided paper (hidden)",
    }
    for s in db.STATUSES:
        if c[s] or s in ("seed", "pending", "relevant", "irrelevant"):
            t.add_row(s, str(c[s]), meaning[s])
    console.print(t)

    last_crawl = conn.execute("SELECT MAX(expanded_at) t FROM paper_state").fetchone()["t"]
    last_review = conn.execute(
        "SELECT MAX(created_at) t FROM judgments WHERE judge = 'human'").fetchone()["t"]
    console.print(f"[dim]Last crawl: {_ago(last_crawl)} · last review: {_ago(last_review)}[/dim]\n")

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
            parts.append(f"{c['unsure']} the LLM was unsure about")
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


@app.command()
def topic(text: Annotated[Optional[str], typer.Argument(help="Description of your research topic.")] = None,
          file: Annotated[Optional[Path], typer.Option("--file", "-f", help="Read the description from a file.")] = None,
          db_path: DbOpt = DEFAULT_DB):
    """Set (or show) the research-topic description the LLM judges relevance against."""
    conn = open_db(db_path)
    if file:
        text = file.read_text()
    if not text:
        current = db.get_setting(conn, "topic")
        if current:
            console.print(current)
        else:
            console.print("No topic set. Example: [b]citecrawl topic \"Zero-knowledge proofs that an image "
                          "was edited only by permitted transformations (crop, resize, ...).\"[/b]")
        return
    db.set_setting(conn, "topic", text.strip())
    console.print("Topic saved. Next: [b]citecrawl triage[/b]")


@app.command()
def triage(model: Annotated[Optional[str], typer.Option(help="Any LiteLLM model string, e.g. anthropic/claude-opus-5-5, openai/gpt-5, ollama/llama3.1. Remembered for next time.")] = None,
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
        console.print("[red]Set a topic description first:[/red] [b]citecrawl topic \"...\"[/b] "
                      "(a few sentences on what counts as relevant works best).")
        raise typer.Exit(1)
    model = model or db.get_setting(conn, "llm_model") or tr.DEFAULT_MODEL
    rows = tr.candidates(conn, model, limit)
    if not rows:
        console.print(f"No pending papers left for {model} to judge.")
        _print_status(conn, db_path)
        return
    system = tr.build_system_prompt(conn, topic_text)
    est = tr.estimate(conn, rows, model, system)
    cost = f"~${est.cost:.2f}" if est.cost is not None else "unknown (model not in LiteLLM's price table)"
    if est.cost == 0:
        cost = "$0 (local/free model)"
    console.print(f"Model [b]{model}[/b], mode [b]{mode}[/b]: {est.papers} papers, "
                  f"~{est.input_tokens:,} input + ~{est.output_tokens:,} output tokens → estimated cost [b]{cost}[/b]")
    console.print("[dim]Output is estimated at ~%d tokens/paper; models that reason before answering "
                  "may use more.[/dim]" % tr.EST_OUTPUT_TOKENS)
    if not yes and not typer.confirm("Proceed?", default=True):
        raise typer.Exit(0)
    db.set_setting(conn, "llm_model", model)

    colors = {"relevant": "green", "irrelevant": "red", "unsure": "yellow"}

    def show(v, i, n):
        title = (db.get_paper(conn, v.paper_id)["title"] or v.paper_id)[:70]
        console.print(f"[{i}/{n}] [{colors[v.label]}]{v.label:<10}[/{colors[v.label]}] {title}  "
                      f"[dim]{v.reason[:100]}[/dim]")

    def err(pid, e):
        console.print(f"[red]✗[/red] {pid}: {str(e)[:150]}")

    started = time.monotonic()
    try:
        result = tr.run(conn, rows, model, system, mode, concurrency, on_verdict=show, on_error=err)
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
    dedup.sweep(conn)
    if time.monotonic() - started > 10:
        from .notify import notify as send_notification
        send_notification("citecrawl: triage finished",
                          f"{counts['relevant']} relevant, {counts['unsure']} unsure")
    _print_status(conn, db_path)


@app.command()
def relabel(paper: Annotated[str, typer.Argument(help="S2 id, DOI, arXiv id, or part of the title.")],
            label: Annotated[str, typer.Argument(help="relevant or irrelevant")],
            db_path: DbOpt = DEFAULT_DB):
    """Change your verdict on a paper you've already reviewed (or that's still pending)."""
    if label not in ("relevant", "irrelevant"):
        console.print("[red]Label must be 'relevant' or 'irrelevant'.[/red]")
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
    if old == label:
        console.print(f"Already {label}: {row['title']}")
        return
    db.judge(conn, row["id"], label, reason="relabel")
    hidden = dedup.sweep(conn, [row["id"]])
    console.print(f"[b]{row['title']}[/b]\n  {old} → [b]{label}[/b]")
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


def main():
    from .sources.semantic_scholar import S2Error
    try:
        app()
    except S2Error as e:
        console.print(f"[red]Error:[/red] {e}")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
