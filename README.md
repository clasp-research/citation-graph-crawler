# citation-graph-crawler

`citecrawl` helps you do a literature search by exploring the citation graph from a few starter papers. It fetches the references and citations of each starter paper, you (or an LLM) mark each new paper relevant or not, and it repeats on the relevant ones until nothing new turns up.

Paper data comes from the [Semantic Scholar Graph API](https://api.semanticscholar.org/api-docs/graph), and [OpenAlex](https://openalex.org) fills in references Semantic Scholar is missing. Each project is a single SQLite file.

## Install

### Using it (no clone needed)

Install with [pipx](https://pipx.pypa.io) (or [uv](https://docs.astral.sh/uv/)). Either one puts `citecrawl` on your PATH in its own isolated environment, so it works from any folder without activating anything:

```sh
pipx install git+ssh://git@github.com/clasp-research/citation-graph-crawler.git
# or: uv tool install git+ssh://git@github.com/clasp-research/citation-graph-crawler.git
```

The repository is private, so this needs GitHub access to it over SSH. To get a specific version once releases are tagged, add `@<tag>` to the URL (e.g. `…/citation-graph-crawler.git@v0.2.0`).

Updating and removing:
```sh
pipx upgrade citecrawl        # or: uv tool upgrade citecrawl
pipx uninstall citecrawl      # or: uv tool uninstall citecrawl
```

Don't have pipx? `brew install pipx && pipx ensurepath` on macOS, or see the [pipx install guide](https://pipx.pypa.io/stable/installation/).

Each project is just its database file (`citecrawl.db`, or wherever `--db` / `CITECRAWL_DB` points), so upgrading `citecrawl` never touches your data. Older project databases are upgraded automatically the next time you open them.

### Developing it

```sh
git clone git@github.com:clasp-research/citation-graph-crawler.git && cd citation-graph-crawler
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

`-e` (editable) means code changes take effect immediately, with no reinstall. Inside `.venv`, `citecrawl` only works after `source .venv/bin/activate` in each new terminal.

**To use your development copy from any terminal and folder**, without activating the venv, install the clone with pipx in editable mode:
```sh
pipx install -e ~/Documents/citation-graph-crawler    # path to your clone
```
After that, `citecrawl` always runs whatever is checked out in the clone, so `git pull` or switching branches updates it with no reinstall. If you've also installed the released version with pipx, `pipx uninstall citecrawl` first: only one can be installed under that name.

### Semantic Scholar API key

```sh
export S2_API_KEY=...   # optional but strongly recommended: https://www.semanticscholar.org/product/api#api-key
```

Without an S2 API key you share Semantic Scholar's public rate limit, which is often congested. `citecrawl` waits and retries on its own, but crawls will be slow. Put the `export` line in your shell profile (e.g. `~/.zshrc`) so every terminal has it.

## Quick start

```sh
citecrawl init                       # create citecrawl.db in the current directory
citecrawl seed 10.1109/SP61157.2025.00097 arXiv:1706.03762 "Some Paper Title"
citecrawl crawl                      # fetch references + citations of the seeds
citecrawl review                     # mark each new paper relevant or not
citecrawl crawl                      # expand the papers you marked relevant
citecrawl status                     # where you are, and what to run next
```

Alternate `crawl` and `review` until `status` says you're done: nothing is left to review and every relevant paper has been crawled.

Or let an LLM do the first pass, unattended:

```sh
citecrawl llm-setup                  # topic, total budget, default model
citecrawl auto                       # loops crawl → LLM triage until only your review is left
citecrawl review                     # in another terminal, any time; your verdicts win
```

## Concepts

**Statuses.** Every paper in a project has a status:

| status | meaning |
|---|---|
| `seed` | a starter paper (always counts as relevant) |
| `pending` | waiting for review |
| `relevant` / `irrelevant` | your verdict, or the LLM's |
| `unsure` | the LLM couldn't decide; waiting for your review |
| `deferred` | cut by `--max-citations`; not queued for review |
| `duplicate` | merged into another record of the same paper; hidden |

**Crawling** fetches the references and citations of every seed and relevant paper that hasn't been crawled yet. New papers become `pending`. A paper that's already in the project keeps its status, but its new citation links are still recorded.

**The review queue** puts first the papers linked to the most relevant papers, then the most-cited ones.

**Your verdict always wins.** Every verdict is saved with who made it (`human`, `llm:<model>`). A human verdict overrides any LLM verdict, and earlier verdicts stay in the history.

**Duplicates.** Semantic Scholar sometimes stores a preprint and its published version as separate papers. You can **merge** two records into one. The merged paper's citation links include both versions' (a paper citing either version counts once), its empty fields (abstract, DOI, …) are filled from the other record, and the stronger verdict of the two wins: a seed always wins, a human verdict beats an LLM one, and otherwise relevant > unsure > irrelevant > pending. The merged-away record gets the status `duplicate` and disappears from review, the graph and counts. The raw citation data is never rewritten; merges are recorded separately.

Which record is kept, by default: the seed, else the published version (DOI, non-preprint venue) over a preprint, else the newer one, else the more cited one.

Three ways duplicates get merged:
- **Automatically**, when two records share a DOI or arXiv id.
- **In review:** a paper that looks like a duplicate of one you've already decided on (similar title plus shared authors within 2 years, or an identical title) shows a yellow ⚠ banner naming it. Press `d` to merge them.
- **`citecrawl duplicates`** goes through suspected pairs among your seed, relevant, pending and unsure papers, including pairs you've already judged both halves of. `--include-irrelevant` also checks papers marked irrelevant. It shows the two records numbered 1 and 2, with the suggested one to keep first, and asks: keep `1` (Enter), keep `2`, `n` not the same paper (remembered, so you aren't asked again), or `l` decide later.

**Missing references.** Semantic Scholar's reference lists have gaps:
- Some publishers (IEEE, for example) withhold reference lists entirely.
- Some listed references don't match any S2 paper. These are usually text mangled by S2's PDF parser, plus non-papers like repos and news articles.

When this happens, `crawl` fetches the paper's reference list from OpenAlex by DOI and converts the DOIs to S2 papers with one batch request. The crawl output shows what happened, e.g. `27 refs (publisher withholds refs from S2; +27 via OpenAlex)`.

The references still missing after that usually have no DOI. Many are IACR ePrint-only papers, which S2 can't look up by ePrint ID. **ePrint recovery** finds those. You turn it on per project with `citecrawl init --include-eprint`; after that, `crawl` and `auto` use it automatically. For each unmatched reference string, it:
1. checks the string against the [IACR ePrint](https://eprint.iacr.org) title listing, stored locally in the project, ignoring spacing, case and punctuation (S2's text for these references is often mangled, e.g. `2022. Nova:Recursivezero-knowledge arguments…`). The listing is one ~7 MB download (about a second), refreshed automatically when it's over a week old. Only titles and authors are used, never PDFs.
2. searches S2 for the clean ePrint titles, many per request, then looks up any not found that way one at a time.

If an ePrint paper isn't on S2 at all, it's stored as an **ePrint-only** paper with an id like `eprint:2024/1066`, using the title, authors and year from the listing. It goes through review like any other paper (its card has an "ePrint only" banner), but it counts as already crawled, because its references and citations would have to come from S2. ePrint seeds that S2 lacks are stored the same way, with a warning.

A reference that has no DOI, isn't found through OpenAlex, and doesn't match an ePrint title is dropped. Those are mostly repos, websites and news articles. A match is accepted only if S2's title agrees with the ePrint title once spacing, case and punctuation are ignored.

**Caching.** Every API response is saved in the project database, so re-runs, resuming after Ctrl-C or a crash, and `--refetch-refs` only send requests for new work.

## Commands

Every command accepts `--db PATH` to choose a project file. You can also set `CITECRAWL_DB`. The default is `./citecrawl.db`.

### `init [PATH] [--include-eprint]`
Create a project database. `--include-eprint` turns on ePrint recovery for the project (see **Missing references** above) and downloads the ePrint title listing. You can run `init --include-eprint` on an existing project to turn it on there; nothing else in the project changes. `status` shows the listing's size and age.

### `seed [IDS...] [-f FILE]`
Add starter papers. An identifier can be a DOI (`10.…`, or a doi.org URL), an arXiv id (`arXiv:1706.03762`, `1706.03762`, or an arxiv.org URL), an IACR ePrint id (`2021/370`, `eprint:2021/370`, or an eprint.iacr.org URL), a Semantic Scholar id or URL, or a title.

ePrint ids need ePrint support (`init --include-eprint`). If it's off, `seed` asks whether to turn it on. If you say no, the ePrint ids are skipped and everything else is seeded. ePrint ids are resolved through the ePrint title listing: the id's title is looked up locally, then searched on S2, with all ePrint seeds sharing one batched request. `-f` reads one identifier per line (lines starting with `#` are ignored). DOI, arXiv and S2 ids are looked up in a single batch request; titles take one request each.

### `crawl`
Fetch references and citations for every seed and relevant paper that hasn't been crawled yet.

| option | |
|---|---|
| `--max-citations N` | keep at most N citing papers per paper (default 500). The rest become `deferred`. Citers are ranked by how many relevant papers they're linked to, then by citation count. S2 returns at most ~10,000 citers for any paper. |
| `--include-deferred` | move all deferred papers into the review queue |
| `--max-depth D` | don't crawl papers more than D hops from a seed |
| `--refetch-refs` | also re-check papers that were already crawled, for example to pick up the OpenAlex fallback or ePrint recovery |
| `--no-openalex` | don't fill gaps from OpenAlex |
| `--no-notify` | no terminal bell or desktop notification when a crawl longer than 10 seconds finishes or fails |

### `review`
Open the review screen in the terminal. It shows papers that are `pending` or that the LLM marked `unsure`. Each card shows the title, authors, venue, year, citation count and abstract, plus which relevant papers it's linked to. When they apply, it also shows the LLM's verdict with its reason and a possible-duplicate warning.

| key | action |
|---|---|
| `y` / ↑ | relevant |
| `n` / ↓ | not relevant |
| `s` / → | skip for now (skipped papers come back once you've been through the rest) |
| `z` / ← | undo |
| `d` | merge into the paper the ⚠ banner names (only shown for suspected duplicates) |
| `o` | open the paper in your browser |
| `q` | quit (every verdict is already saved) |

The on-screen buttons work with the mouse. Scroll long abstracts with the mouse wheel or trackpad.

### `status`
Show paper counts by status, how many seed/relevant papers still need crawling ("to crawl"), and when you last crawled and reviewed, followed by numbered next steps.

### `duplicates [--include-irrelevant]`
Go through suspected duplicate pairs one by one and merge them; see **Duplicates** above. By default it skips papers marked irrelevant.

### `relabel PAPER relevant|irrelevant|review`
Change a verdict, yours or the LLM's. `review` sends the paper back to your review queue. The LLM can't override that; it waits for your verdict.

`PAPER` can be an S2 id or the 8-character id prefix shown in `triage`/`auto` output (e.g. `citecrawl relabel 3815339f irrelevant`), a DOI, an arXiv id, or part of the title. If it matches several papers, they're listed with their ids so you can pick one. Seeds can't be relabelled. A paper relabelled `relevant` gets crawled on the next `crawl` or `auto` round.

### `llm-setup`
Set up the LLM features (`triage`, `auto`) for this project. With no options, it asks for each setting in turn; press Enter to keep the current value. Afterwards it shows the settings and how much of the budget is spent.

| option | |
|---|---|
| `--topic TEXT` / `--topic-file FILE` | the research-topic description the LLM judges relevance against. A few sentences on what is and isn't relevant works best. |
| `--budget DOLLARS` | the **project budget**: a total cap on LLM spending across every `triage` and `auto` run. Restarting doesn't reset it. `0` removes it. |
| `--model M` | the default model, e.g. `anthropic/claude-opus-5-5` (used if none is set), `anthropic/claude-haiku-5-5`, `openai/gpt-5`, `ollama/llama3.1` |

Spending is tracked by recording the cost of each LLM verdict as it's made. LiteLLM computes that cost from the request's token counts and its price table, so it's a close estimate, not your provider's bill; check your provider's usage page for the real figure. To see the tracked spending per model:
```sh
citecrawl sql "SELECT judge, COUNT(*), ROUND(SUM(cost), 2) FROM judgments WHERE judge LIKE 'llm:%' GROUP BY judge"
```

### `triage`
Have an LLM judge pending papers. It works with any model [LiteLLM](https://docs.litellm.ai/docs/providers) supports, including local ones. Put the provider's API key in the usual environment variable (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, …); local Ollama models don't need one.

| option | |
|---|---|
| `--model M` | use a different model for this run only (the default comes from `llm-setup`) |
| `--mode hybrid` | (default) relevant/irrelevant verdicts are applied, and `unsure` papers go to your review queue |
| `--mode auto` | `unsure` is recorded as irrelevant, so the crawl only grows through papers the LLM is confident about |
| `--limit N` | judge at most N papers, in review-queue order |
| `--concurrency N` | parallel requests (default 4) |
| `-y`, `--yes` | skip the cost confirmation |

The project budget from `llm-setup` applies: `triage` won't start once it's used up, and it stops partway through if the budget runs out. Before running, `triage` shows the number of papers, a token estimate and an estimated cost (from LiteLLM's price table), then asks you to confirm. For about 440 papers the estimate is roughly $3.50 with Claude Opus 5.5, $1.75 with Sonnet 5.5, $0.10 with Haiku 5.5, and $0 with a local Ollama model. Models that reason before answering can cost somewhat more.

The model sees your topic, the seed titles, and each paper's title, authors, venue, abstract and links to relevant papers. It's told to answer `unsure` whenever it's in doubt. A paper is never sent to the same model twice. Verdicts are saved as they arrive, so Ctrl-C is safe. A bad API key or unknown model stops the run immediately.

### `auto`
Run crawl → LLM triage → crawl → … unattended, until nothing is left for it to do except your review. Every round crawls each seed and relevant paper that hasn't been crawled yet, then triages every pending paper. When it stops, you get a ping (bell and desktop notification) and a summary.

Before starting, it shows the topic, model, triage mode, budget, crawl settings, current workload and database, and asks you to confirm (`-y` skips this). While it runs, every line is timestamped and tagged with the round number (`14:02:11 r3 crawl 4/12 · …`), and each LLM verdict line starts with the paper's id prefix for `relabel`.

You can run `citecrawl review` in another terminal at the same time. Your verdicts override the LLM's, and papers you mark relevant are crawled in the next round. Ctrl-C stops safely, and running `auto` again picks up where it left off.

| option | |
|---|---|
| `--budget DOLLARS` | optional extra cap for this run alone. The project budget from `llm-setup` always applies, and whichever runs out first stops the run. Requests already in flight finish, so spending can overshoot by at most `concurrency − 1` requests. If neither budget is set, the preflight warns that nothing limits spending. A model missing from LiteLLM's price table can't be tracked, and the preflight warns about that too. |
| `--model`, `--mode`, `--concurrency` | as for `triage` |
| `--max-citations`, `--max-depth`, `--no-openalex` | as for `crawl` |
| `-y`, `--yes` | skip the confirmation |
| `--no-notify` | no ping at the end |

It stops when: nothing is left to crawl or triage (**done**; whatever remains is pending or `unsure` papers waiting for you), a budget is reached, Semantic Scholar or the LLM returns an error it can't recover from, or you press Ctrl-C. A paper whose LLM response fails to parse twice is left for you.

### `graph [-o FILE]`
Explore the citation graph in your browser: which papers your relevant papers lean on, and how the relevant papers group into lines of work. `citecrawl graph` starts a small local server (reachable only from this computer) and opens the page. Refresh the page to pick up new verdicts; Ctrl-C stops the server. `-o graph.html` writes a standalone file with the data embedded instead, for sharing.

- **Which papers appear:** your seed and relevant papers (filled), plus **hubs**: papers you haven't marked relevant that at least 3 relevant papers cite (`--hub-min N`). Hubs are drawn hollow; they're the important papers you may have missed or set aside. A toggle adds pending and unsure papers (dashed).
- **Size:** how many of your relevant papers cite the paper (not its overall citation count).
- **Layout:** papers that cite the same works sit close together, so related lines of work form visible groups. It's computed in Python, so it's the same every time and doesn't move when you change which papers are shown.
- **Most cited by your relevant papers:** a ranked list beside the graph. Hollow entries are papers you haven't marked relevant.
- **Hover** a paper for its title, authors and year, with its citation links highlighted. **Click** it (or a list entry) for the details at the top of the sidebar: abstract, venue, status, citation counts, link, and its neighbours among your relevant papers. Esc, × or clicking the background closes it.
- Edges are citation links, drawn undirected. The page loads Cytoscape.js from cdnjs, so it needs internet access.

### `rejudge [--all]`
Have the LLM judge again papers it has already judged, for example after you improve the topic with `llm-setup`. By default it re-judges the papers the LLM marked `unsure`; `--all` also re-judges its relevant and irrelevant verdicts. Papers you've judged yourself are never sent, since your verdict wins anyway. The new verdict replaces the old one, which stays in the history. Like `triage`, it shows the estimated cost and asks before running, respects the project budget, and takes `--model`, `--mode`, `--limit`, `--concurrency` and `-y`.

A paper the LLM had marked relevant may already have been crawled. If the re-judge marks it irrelevant, the papers found through it stay in the project, the same as with `relabel`.

### `export [-o FILE] [--status S ...]`
Write papers as CSV. By default it exports seed and relevant papers to stdout. Repeat `--status` to include several statuses. Columns: id, title, authors, year, venue, citation_count, status, depth, doi, url. For other columns (abstract, arxiv_id, …), use `sql … --format csv` on `v_papers`.

### `sql QUERY | -f FILE [--format table|csv|json]`
Run a read-only SQL query against the project. Writes are rejected. You can query the tables (`papers`, `edges`, `canon_edges`, `merges`, `judgments`, `paper_state`, `settings`) or these views:

| view | contents |
|---|---|
| `v_papers` | every paper's metadata plus its status and depth, with authors as a comma-separated string |
| `v_relevant` | `v_papers` limited to seed and relevant papers |
| `v_frontier` | remaining work: `todo = 'review'` (pending) or `'expand'` (relevant but not yet crawled) |
| `v_relevant_links` | for each paper, how many seed/relevant papers it cites or is cited by (the review queue's sort key) |

For example, irrelevant papers that many relevant papers link to (worth a second look):
```sh
citecrawl sql "SELECT title, relevant_links FROM v_relevant_links WHERE status = 'irrelevant' ORDER BY relevant_links DESC LIMIT 10"
```

## Environment variables

| variable | |
|---|---|
| `CITECRAWL_DB` | default project file (instead of `./citecrawl.db`) |
| `S2_API_KEY` | Semantic Scholar API key (recommended) |
| `OPENALEX_API_KEY` | optional OpenAlex API key |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, … | credentials for `triage`, depending on the model |

## Development

```sh
python -m pytest
```

Tests don't use the network. The Semantic Scholar, OpenAlex and LLM calls are replaced by fakes.
