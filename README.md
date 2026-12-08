# citation-graph-crawler

A tool for exploring the citation graph out from a set of starter papers. It pulls the references and citations of each seed, you mark each new paper relevant or not, and it repeats on the relevant ones until nothing new and relevant turns up. Data comes from the [Semantic Scholar Graph API](https://api.semanticscholar.org/api-docs/graph). Everything is stored in one SQLite file.

## Install

```sh
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
export S2_API_KEY=...   # optional but recommended: https://www.semanticscholar.org/product/api#api-key
```

## Workflow

```sh
citecrawl init                       # creates citecrawl.db (or: citecrawl init myproject.db + --db / CITECRAWL_DB)
citecrawl seed 10.1145/3292500.3330701 arXiv:1706.03762 "Some Paper Title"
citecrawl crawl                      # fetch refs + citers of seeds and relevant papers
citecrawl review                     # y/↑ relevant, n/↓ not, s/→ skip, z/← undo, o open, q quit
citecrawl crawl                      # expand what you marked relevant; repeat until `status` says done
citecrawl status                     # where you left off + what to run next
```

`crawl` rings the terminal bell and sends a desktop notification (macOS, or Linux with `notify-send`) when a crawl that took over 10 seconds finishes or stops on an error. Turn this off with `--no-notify`.

To change a verdict later, run `citecrawl relabel <paper> relevant|irrelevant`. `<paper>` can be an S2 id, DOI, arXiv id, or part of the title; if several papers match, it lists them so you can pick an id. A paper relabelled relevant gets expanded on the next `crawl`.

Seeds can be DOIs, arXiv ids, Semantic Scholar ids/URLs, doi.org/arxiv.org URLs, or titles.

### Crawl options
- `--max-citations N` (default 500): highly cited papers can have tens of thousands of citers. Only the top N are queued for review. Citers are ranked by how many already-relevant papers they're linked to, then by citation count. The rest are kept as `deferred`. A deferred paper becomes pending automatically if a later crawl reaches it through another paper, or you can run `crawl --include-deferred` to queue them all.
- `--max-depth D`: don't expand papers more than D hops from a seed.
- Semantic Scholar only returns the first ~10,000 citers of any paper.

**Duplicates:** Semantic Scholar sometimes stores a preprint and its published version as separate papers. Each new paper is compared with the papers you've already decided on:
- **Confirmed duplicate** (same DOI or arXiv id): marked `duplicate` and hidden from review. If the original is a seed or relevant, the duplicate is still expanded, because people often cite the preprint.
- **Possible duplicate** (similar title plus shared authors within 2 years, or an identical title): stays in the review queue with a yellow ⚠ banner naming the paper it may duplicate. Judge it as usual.

API responses are cached in the database, so re-running is cheap.

## Export and SQL

```sh
citecrawl export -o related.csv                 # seed + relevant papers as CSV
citecrawl export --status irrelevant            # any status; repeat --status for several
citecrawl sql "SELECT title, year FROM v_relevant ORDER BY year"
citecrawl sql -f query.sql --format csv         # table (default), csv, or json
```

`sql` is read-only. You can query the raw tables (`papers`, `edges`, `judgments`, `paper_state`) or these views:

| view | contents |
|---|---|
| `v_papers` | every paper's metadata plus its status and depth, with authors as a comma-separated string |
| `v_relevant` | `v_papers` limited to seed and relevant papers |
| `v_frontier` | remaining work: `todo = 'review'` (pending) or `'expand'` (relevant but not yet crawled) |
| `v_relevant_links` | for each paper, how many seed/relevant papers it cites or is cited by (the review queue's sort key) |

Example: irrelevant papers that many relevant papers link to (worth a second look):
```sh
citecrawl sql "SELECT title, relevant_links FROM v_relevant_links WHERE status = 'irrelevant' ORDER BY relevant_links DESC LIMIT 10"
```

## Development

```sh
python -m pytest
```
