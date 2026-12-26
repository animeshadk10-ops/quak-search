# Quak Search (`agent-search/1`)

An agent-first local HTTP search engine built for **Quackathon × Hack the Flame 2.0**.

Instead of dumping 40,000-token HTML pages back to an AI agent, Quak Search exposes the three-step `agent-search/1` contract so agents discover ranked sources, inspect a lightweight outline with safety warnings, and extract only the exact section, table, or chart slice they need.

## Architecture

- **`POST /find`** ([`quak_search/search.py`](quak_search/search.py)) — Queries either benchmark test-site search (`source.search_url`) or parallel open-web + primary-source resolvers (DuckDuckGo HTML, SEC EDGAR 10-K search, IETF RFCs, IANA registries, Python PEPs). Scores candidates by query relevance, `role` alignment (`finance`, `engineering`, `security`, etc.), `freshness.max_age_days`, and domain trust while demoting SEO/affiliate listicles.
- **`POST /inspect`** ([`quak_search/parser.py`](quak_search/parser.py)) — Fetches and parses HTML, Markdown tables, SVG/canvas charts, and PDFs (`pdfplumber`) into <= 200 addressable slices (`section`, `table`, `chart`) with `tiktoken` token counts, publication dates, and warnings (`injection`, `outdated`, `login_required`, `partial`).
- **`POST /open`** ([`quak_search/app.py`](quak_search/app.py)) — Returns only the requested `slice_id` with its content, document date, and warnings, strictly bounded under the 256 KiB payload limit.
- **Security & Auth** ([`quak_search/security.py`](quak_search/security.py), [`quak_search/fetcher.py`](quak_search/fetcher.py)) — Enforces SSRF URL validation, strips hidden CSS/HTML-comment prompt injections, emits `injection` warnings on suspicious directives, and handles origin-scoped `account` cookies/form logins plus headless Edge/Chrome fallback for empty SPA shells.
- **Cache** ([`quak_search/cache.py`](quak_search/cache.py)) — Thread-safe in-memory LRU+TTL cache keyed by `(url, account_fingerprint)` so `/inspect` -> `/open` hits memory in milliseconds.

## Quickstart

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Run unit & API tests

```bash
python -m pytest -v
```

### 3. Run the server locally

```bash
python server.py --port 8787
```

### 4. Verify with the official Flame benchmark runner

On Linux / macOS / WSL:

```bash
export ENGINE_CMD="python3 server.py --port 8787"
export PORT=8787
export QUERY="RFC 9110 proxy transformed 214"
bash run-benchmark.sh
```

On Windows (Git Bash):

```bash
export ENGINE_CMD="python server.py --port 8787"
export PORT=8787
export QUERY="RFC 9110 proxy transformed 214"
bash run-benchmark.sh
```

Expected last line: `Engine smoke check passed.`

### 5. Run practice or final submission

```bash
MODE=practice NAME="Your Name" TEAM_NAME="Your Team" EMAIL="you@example.com" ENGINE_NAME="Quak Search" \
  ENGINE_CMD="python server.py --port 8787" PORT=8787 bash run-benchmark.sh
```

Replace `MODE=practice` with `MODE=final` when ready for the official submission.

## How Produck Was Used

- Installed the Produck Antigravity plugin (`produck`) and linked the workspace environment.
- Used `/draw-theme` (`produck_draw_theme`) to pull the **Hack the Flame 2.0 — Build a search engine for agents** theme, blockers, and `agent-search/1` specification.
- Structured the implementation around the benchmark's six failure modes (ranking vs. spam, JS/auth access, freshness/version drift, prompt-injection safety, slice extraction, and multi-hop evidence).
