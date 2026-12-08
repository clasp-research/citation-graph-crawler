"""Command-line entry point."""
from __future__ import annotations

import os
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
          db_path: DbOpt = DEFAULT_DB):
    """Fetch references and citations for every seed/relevant paper not yet expanded."""
    conn = open_db(db_path)
    if include_deferred:
        n = crawler.promote_deferred(conn)
        console.print(f"Moved {n} deferred papers to pending.")
    todo = db.to_expand(conn, max_depth)
    if not todo:
        console.print("Nothing to expand. Review pending papers with [b]citecrawl review[/b].")
        _print_status(conn)
        return
    src = source(conn)

    def progress(i, total, row):
        p = db.get_paper(conn, row["paper_id"])
        console.print(f"[{i + 1}/{total}] expanding [b]{(p['title'] or row['paper_id'])[:90]}[/b]")

    result = crawler.crawl(conn, src, max_depth, max_citations, on_progress=progress)
    dups = dedup.sweep(conn)
    for e in result.expanded:
        msg = f"    {e.references} refs, {e.citations} citers → {e.new_pending} new to review"
        if e.deferred:
            msg += f" ([yellow]{e.deferred} deferred by --max-citations[/yellow])"
        console.print(msg)
    if dups:
        console.print(f"Hid {dups} duplicate record(s) of already-decided papers (e.g. preprints).")
    pending = db.status_counts(conn)["pending"]
    console.print(f"\n[b]{pending}[/b] papers to review "
                  f"({src.requests_made} API requests). Next: [b]citecrawl review[/b]")


@app.command()
def review(db_path: DbOpt = DEFAULT_DB):
    """Open the terminal review UI."""
    from .review.tui import run_review
    conn = open_db(db_path)
    dedup.sweep(conn)
    n = run_review(conn)
    console.print(f"Labelled {n} papers.")
    _print_status(conn)


def _print_status(conn):
    c = db.status_counts(conn)
    t = Table(title="Papers by status")
    t.add_column("status")
    t.add_column("count", justify="right")
    for s in db.STATUSES:
        t.add_row(s, str(c[s]))
    console.print(t)
    unexpanded = len(db.to_expand(conn))
    if unexpanded:
        console.print(f"{unexpanded} seed/relevant papers not yet expanded → [b]citecrawl crawl[/b]")
    elif c["pending"]:
        console.print(f"{c['pending']} papers awaiting review → [b]citecrawl review[/b]")
    else:
        console.print("[green]Done:[/green] nothing pending and every relevant paper has been expanded.")


@app.command()
def status(db_path: DbOpt = DEFAULT_DB):
    """Show counts and what to do next."""
    _print_status(open_db(db_path))


def main():
    from .sources.semantic_scholar import S2Error
    try:
        app()
    except S2Error as e:
        console.print(f"[red]Error:[/red] {e}")
        raise SystemExit(2)


if __name__ == "__main__":
    main()
