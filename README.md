# lumo-mcp-tools

Small, self-contained MCP (Model Context Protocol) servers for Lumo
(Proton's AI assistant) and any other MCP client — Claude Desktop,
Cursor, etc. Stdio transport, minimal dependencies, no telemetry, no
accounts.

Both servers were built to extend Lumo's desktop client with
capabilities the assistant can then invoke as ordinary tools, and were
tested end-to-end in daily use before release.

| Server | What it does | Dependencies |
|---|---|---|
| **lumo-time** | Verified machine clock: epoch, UTC/local ISO, IANA timezone, offset, DST, weekday — computed in code, never by LLM calendar arithmetic | stdlib only |
| **lumo-search** | Keyless metasearch (DuckDuckGo, Bing, Google, Brave, Yahoo, more via `ddgs`) + URL content extraction. A free, unmetered "deep dive" search tier outside any built-in search budget | [ddgs](https://github.com/deedy5/ddgs) |

## Why

- **lumo-time** exists because LLMs guess dates and weekdays and are
  confidently wrong. This server makes the machine the time authority:
  the assistant calls `get_time()` / `get_time_in(zone)` and never
  derives a weekday from memory again.
- **lumo-search** exists because hosted assistants ration web search
  with per-message budgets. This server provides a free, keyless
  search channel via the `ddgs` metasearch library — useful as an
  explicit "deep dive" escalation when a question genuinely needs many
  queries, or when built-in budgets/extraction are exhausted.

## Installation

### 1. Get Python 3.9+ and the ddgs dependency

lumo-time needs nothing but stdlib. lumo-search needs the
[`ddgs`](https://github.com/deedy5/ddgs) package. Recommended: a
dedicated venv.

```bash
python3 -m venv ~/.ddgs
~/.ddgs/bin/python3 -m pip install ddgs
```

Note (macOS): system Python may refuse global pip installs (PEP 668).
A venv avoids the problem entirely.

### 2. Test the servers standalone

```bash
~/.ddgs/bin/python3 -m py_compile lumo-time.py lumo-search.py
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}' \
  | ~/.ddgs/bin/python3 lumo-time.py
```

Expected: a JSON-RPC response with `serverInfo`.

### 3. Register with your MCP client

Use **absolute paths** — GUI-launched apps don't inherit your shell
PATH.

Lumo desktop (Settings → Connectors → custom/MCP):
```
command: /Users/<you>/.ddgs/bin/python3
args:    ["/Users/<you>/path/to/lumo-search.py"]
```

Generic MCP config (Claude Desktop / Cursor JSON style):
```json
{
  "mcpServers": {
    "lumo-time": {
      "command": "/Users/<you>/.ddgs/bin/python3",
      "args": ["/Users/<you>/path/to/lumo-time.py"]
    },
    "lumo-search": {
      "command": "/Users/<you>/.ddgs/bin/python3",
      "args": ["/Users/<you>/path/to/lumo-search.py"]
    }
  }
}
```

### 4. Verify inside the client

After registration, the client should list the tools:

- `get_time`, `get_time_in`
- `search_text`, `search_news`, `search_images`, `search_videos`,
  `search_books`, `extract_content`

Try one real search in the client to confirm end-to-end behavior.

## Tools

### lumo-time
- `get_time()` — epoch seconds, UTC ISO, local ISO, IANA zone, offset,
  DST flag, weekday.
- `get_time_in(zone)` — same payload for any IANA zone (travel checks).

### lumo-search
- `search_text(query, max_results, region, timelimit, backend)` — web
  search. Regions: wt-wt (world), us-en, uk-en, jp-jp, tw-tzh. Backend:
  comma-delimited engine list; default **yandex,google** (per-backend
  A/B testing showed yandex/google give the cleanest results, while
  bing injects off-topic padding). Available engines: bing, brave,
  duckduckgo, google, grokipedia, mojeek, startpage, yandex, yahoo,
  wikipedia.
- `search_news(...)` — news search; `timelimit=d` for headlines.
  Default backend: bing,yahoo.
- `search_images(query, max_results, region)` — image URL search.
- `search_videos(query, max_results, region)` — video search.
- `search_books(query, max_results)` — book metadata search.
- `extract_content(url, fmt)` — fetch a page as markdown/plain/rich
  text, capped at 200 KB.

**Response schema (v0.3.0+):** searches return a JSON object, not a
bare array:

```json
{
  "results": [ {"title": "...", "href": "...", "body": "..."} ],
  "meta": {
    "n_results": 7,
    "dropped_empty_or_duplicate": 1,
    "distinct_domains": 6,
    "relevance": "ok",
    "note": ""
  }
}
```

Hollow results (no URL) and exact duplicates are filtered
server-side. `meta.relevance` is a heuristic — not semantic analysis,
just survivor count and domain diversity — so `"low"` means "thin or
low-diversity coverage; treat individual hits with skepticism and
consider re-querying with an explicit backend." **Response schema
(v0.3.0+, extended in v0.5.0):** see [CHANGELOG.md](CHANGELOG.md) for
the full versioned history.

**Engine tagging (v0.5.0+) and the pinning posture.** Every result
carries an `engine` field; `meta.engine_counts` summarizes the
contribution split. Field testing showed upstream engine quality
*rotates* — the same engine was the dominant junk source in one
session and the only 7/7-relevant performer in another, so no
hard-coded "best engine" survives contact. Recommended workflow
during ranking instability: query once on the default multi-engine
blend, check the `engine` tags on the *relevant* results, then pin
`backend` to the performer and re-query. A single-engine query is
also immune to one bad engine dominating the interleaved ranking.

## Known quirks & limitations

- **ddgs version notes (as of 9.8.0):** the upstream README documents
  features missing from the PyPI release: no bundled `mcp` extra, no
  `DDGS.extract()` method. `extract_content` therefore uses a stdlib
  fetch + HTML-strip fallback and auto-upgrades if a future ddgs ships
  `extract`.
- **Rate limits.** ddgs scrapes result pages and is soft-rate-limited
  upstream. Pace to roughly ≤10 calls/min; on rate-limit errors, back
  off ~30 s. The server tracks recent failures and prepends a pacing
  warning to results when things look risky.
- **JS-heavy pages.** `extract_content` is a plain HTTP fetch —
  heavily JS-rendered sites (e.g. some Shopify/Mercari product pages)
  may return navigation boilerplate instead of product info.
- **Japanese queries.** On the `auto` backend, Japanese-language
  queries sometimes return irrelevant results; passing an explicit
  `backend: "google"` fixes it in practice.
- **Transient search errors** occasionally occur upstream (notably
  ddgs 9.8.0's temporary DuckDuckGo client intermittently failing TLS
  negotiation with "Unsupported protocol version 0x304"). The server
  auto-retries such failures once with the DuckDuckGo engine excluded,
  and all execution failures are prefixed with a loud
  "SEARCH FAILED — DO NOT WRITE RESULTS" banner so calling agents
  don't fill the gap with invented results. A retry after that is
  still usually sufficient.

## Usage policy template

Servers like these shift cost (from a hosted budget to your own
machine/upstream services). A light governance layer helps prevent
them from silently replacing more careful default tools:

1. **Tiering** — default to built-in tools; escalate to the free tier
   only on explicit triggers ("deep dive") or budget exhaustion.
2. **Announce the mode** — say when entering/exiting escalation modes
   so it's auditable in the transcript.
3. **Privacy invariant** — no private context in queries regardless of
   which pipe carries them.
4. **Rate-limit discipline** — respect upstream soft limits; back off
   on errors; treat failures as patience events, not bugs to power
   through.

## License

MIT.
