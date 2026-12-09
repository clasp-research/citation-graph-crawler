"""Terminal UI for human relevance review (Textual)."""
from __future__ import annotations

import json
import sqlite3
import webbrowser

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Footer, Header, Static

from .. import db, dedup


def paper_link(row) -> str:
    if row["url"]:
        return row["url"]
    if row["doi"]:
        return f"https://doi.org/{row['doi']}"
    return f"https://www.semanticscholar.org/paper/{row['id']}"


def render_card(conn: sqlite3.Connection, row) -> str:
    authors = json.loads(row["authors_json"]) if row["authors_json"] else []
    if len(authors) > 8:
        authors = authors[:7] + [f"… +{len(authors) - 7} more"]
    meta = " · ".join(
        str(x) for x in (row["venue"], row["year"],
                         f"{row['citation_count']} citations" if row["citation_count"] is not None else None)
        if x
    )
    lines = []
    if row["possible_duplicate_of"]:
        orig = db.get_paper(conn, row["possible_duplicate_of"])
        if orig is not None:
            lines += [
                f"[black on yellow] ⚠ POSSIBLE DUPLICATE [/] (press [b]d[/b] to merge) of the {orig['status']} paper "
                f"[b]{escape(orig['title'] or '(untitled)')}[/b] "
                f"({escape(str(orig['venue'] or '?'))}, {orig['year'] or '?'})",
                "",
            ]
    if row["id"].startswith("eprint:"):
        lines += ["[black on cyan] ePrint only [/] Semantic Scholar doesn't have this paper, so its "
                  "references and citations can't be crawled.", ""]
    lines += [
        f"[b]{escape(row['title'] or '(untitled)')}[/b]",
        f"[i]{escape(', '.join(authors) or 'Unknown authors')}[/i]",
        f"[dim]{escape(meta)}[/dim]",
        "",
    ]
    if row["abstract"]:
        lines.append(escape(row["abstract"]))
    else:
        lines.append(f"[yellow]No abstract available.[/yellow] Press [b]o[/b] to open: {escape(paper_link(row))}")
    llm = db.latest_llm_judgment(conn, row["id"])
    if llm:
        color = {"relevant": "green", "irrelevant": "red", "unsure": "yellow"}[llm["label"]]
        lines += ["", f"[b]{escape(llm['judge'])}[/b] says [{color}][b]{llm['label'].upper()}[/b][/{color}]: "
                      f"{escape(llm['reason'] or '')}"]
    via = db.found_via(conn, row["id"])
    if via:
        lines += ["", "[b]Found via[/b]"]
        for direction, title in via[:6]:
            arrow = "cites" if direction == "cites" else "cited by"
            lines.append(f"  {arrow}: {escape(title)}")
        if len(via) > 6:
            lines.append(f"  … and {len(via) - 6} more relevant papers")
    lines += ["", f"[dim]depth {row['depth']} · {row['id']}[/dim]"]
    return "\n".join(lines)


class ReviewApp(App):
    TITLE = "citecrawl review"
    CSS = """
    #card { padding: 1 2; }
    #buttons { height: 3; dock: bottom; padding: 0 1; }
    #buttons Button { margin: 0 1; }
    #empty { padding: 2 4; }
    """
    BINDINGS = [
        Binding("y,up", "label('relevant')", "Relevant", key_display="y/↑"),
        Binding("n,down", "label('irrelevant')", "Not relevant", key_display="n/↓"),
        Binding("s,right", "skip", "Skip for now", key_display="s/→"),
        Binding("z,left", "undo", "Undo", key_display="z/←"),
        Binding("o", "open", "Open"),
        Binding("d", "merge_duplicate", "Merge duplicate"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, conn: sqlite3.Connection, status=db.REVIEW_STATUSES):
        super().__init__()
        self.conn = conn
        self.queue_status = status
        self.skipped: set[str] = set()
        self.history: list[str] = []  # paper ids labelled this session, for undo
        self.current = None

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll():
            yield Static(id="card")
        with Horizontal(id="buttons"):
            yield Button("Relevant (y / ↑)", id="relevant", variant="success")
            yield Button("Not relevant (n / ↓)", id="irrelevant", variant="error")
            yield Button("Skip for now (s / →)", id="skip")
            yield Button("Undo (z / ←)", id="undo")
        yield Footer()

    def on_mount(self) -> None:
        self.load_next()

    def update_counts(self) -> None:
        c = db.status_counts(self.conn)
        self.sub_title = (
            f"{c['pending'] + c['unsure']} to review · {c['relevant'] + c['seed']} relevant · "
            f"{c['irrelevant']} irrelevant · {len(self.history)} this session"
            + (f" · {len(self.skipped)} skipped" if self.skipped else "")
        )

    def show(self, row) -> None:
        self.current = row
        card = self.query_one("#card", Static)
        if row is None:
            card.update(
                "[b]No papers left to review.[/b]\n\n"
                "Run [b]citecrawl crawl[/b] to expand the papers you marked relevant, "
                "then review again. Press [b]q[/b] to quit"
                + (", or [b]z[/b] to undo." if self.history else ".")
            )
        else:
            card.update(render_card(self.conn, row))
            self.query_one(VerticalScroll).scroll_home(animate=False)
        self.update_counts()

    def load_next(self) -> None:
        rows = db.review_queue(self.conn, self.queue_status, exclude=self.skipped)
        if not rows and self.skipped:
            # Everything else is done: cycle back through the skipped papers.
            self.notify(f"Back to the {len(self.skipped)} paper(s) you skipped")
            self.skipped.clear()
            rows = db.review_queue(self.conn, self.queue_status)
        self.show(rows[0] if rows else None)

    def action_label(self, label: str) -> None:
        if self.current is None:
            return
        pid = self.current["id"]
        db.judge(self.conn, pid, label)
        self.history.append(pid)
        self.skipped.discard(pid)
        if n := dedup.sweep(self.conn, [pid]):
            self.notify(f"Hid {n} duplicate record(s) of this paper")
        self.load_next()

    def action_skip(self) -> None:
        if self.current is not None:
            self.skipped.add(self.current["id"])
            self.load_next()

    def action_undo(self) -> None:
        if not self.history:
            self.notify("Nothing to undo")
            return
        pid = self.history.pop()
        db.undo_last_judgment(self.conn, pid)
        self.show(db.get_paper(self.conn, pid))

    def action_merge_duplicate(self) -> None:
        from .. import dedup
        if self.current is None or not self.current["possible_duplicate_of"]:
            self.notify("This paper isn't flagged as a possible duplicate.")
            return
        other = db.get_paper(self.conn, self.current["possible_duplicate_of"])
        if other is None:
            return
        keep, dup = dedup.preferred(self.current, other)
        kept = db.merge(self.conn, keep["id"], dup["id"])
        title = (db.get_paper(self.conn, kept)["title"] or "")[:60]
        self.notify(f"Merged: kept “{title}” ({db.get_state(self.conn, kept)['status']})")
        self.skipped.discard(self.current["id"])
        self.load_next()

    def action_open(self) -> None:
        if self.current is not None:
            webbrowser.open(paper_link(self.current))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid in ("relevant", "irrelevant"):
            self.action_label(bid)
        elif bid == "skip":
            self.action_skip()
        elif bid == "undo":
            self.action_undo()


def run_review(conn: sqlite3.Connection, status=db.REVIEW_STATUSES) -> int:
    app = ReviewApp(conn, status)
    app.run()
    return len(app.history)
