# Changelog

All notable changes to this project are documented here. Format
loosely follows [Keep a Changelog](https://keepachangelog.com/);
versioning is semantic-ish (breaking response-schema changes bump
the minor version; the server reports its version in `serverInfo`).

## [0.6.0] — 2026-12-14

### Added
- `extract_content` accepts an optional **`max_bytes`** parameter
  (1KB-1MB, default 200KB) bounding the *returned text* (post
  HTML-stripping), so callers can pull a bounded slice of a large
  page instead of betting on its size.
- Payload reports the effective `max_bytes` alongside `truncated`.
- Out-of-range values are rejected with a clear validation message.

### Motivation
Feature request from field testing: at the fixed 200KB default, one
large page could flood a caller's context in a single call. The cap
binds returned text, not the raw download — what floods context is
the stripped text, not the wire size.

## [0.5.0] — 2026-12-14

### Added
- **Per-result engine tagging.** Every search result now carries an
  `engine` field identifying the upstream engine that served it.
- `meta.engine_counts` — per-engine contribution summary per call.

### Motivation
Field testing (two independent sessions) showed that upstream
*engine quality rotates*: the same engine dominated junk results in
one session and delivered 7/7 relevance in the next. try/except cannot
filter an engine that succeeds at returning garbage — identification
was the fix. Junk results are now attributable and excludable via the
`backend` parameter. README documents the recommended posture: query
once on the default blend, check `engine` tags on the *relevant*
results, pin `backend` to the performer, re-query.

## [0.4.0] — 2026-12-13

### Changed
- **Per-engine isolation with graceful degradation.** When a tool
  accepts a backend list, each engine is called separately inside
  its own try/except. One engine failing (rate limit, TLS negotiation
  error, parsing crash) degrades to partial results from survivors
  instead of failing the whole call.
- Total failure now only occurs when *every* engine fails, and the
  error includes per-engine detail.
- `meta.engines_ok` / `meta.engines_failed` report the survival split.

### Fixed
- Intermittent `ValueError: Unsupported protocol version 0x304`
  (upstream TLS/HTTP2 negotiation wobble, edge-server-dependent)
  previously killed entire calls; failures are now contained
  per-engine. Observed firing across both duckduckgo and non-DDG
  backends — an earlier attribution to the DDG client alone was
  too narrow and is corrected in the record.

## [0.3.0] — 2026-12-13

### Added
- **Result quality gate.** Hollow-shell results (no URL) and exact
  (title, URL) duplicates are filtered server-side.
- **Relevance metadata.** Responses now return
  `{"results": [...], "meta": {...}}` with `n_results`,
  `dropped_empty_or_duplicate`, `distinct_domains`, and a heuristic
  `relevance: low|ok` marker (survivor count + domain diversity —
  explicitly *not* semantic relevance).
- Search results are gathered from `cap * 2` raw hits before
  filtering, so filtering doesn't starve the returned page.

### Changed
- **BREAKING:** search responses changed from a bare JSON array to
  the wrapped `{results, meta}` object above. Consumers must read
  `payload["results"]`.
- Default backend for `search_text` is now `yandex,google` (was
  `auto`); `search_news` defaults to `bing,yahoo`. Per-backend A/B
  testing on a failing query showed: bing injecting off-topic
  duplicates, brave returning empty-href shells, yandex the most
  precise for locale/real-estate queries. (Later field evidence
  showed engine quality rotates — hence 0.5.0's pinning doctrine.)

## [0.2.x] — 2026-12-11

### Added
- `SEARCH FAILED — DO NOT WRITE RESULTS FROM THIS RESPONSE` banner
  prefixes all execution errors, so calling agents treat failure as
  failure rather than filling the gap with invented results.
- One automatic retry on the 0x304 negotiation error (later
  superseded by 0.4.0's broader per-engine isolation).

### Notes
- Initial public release (README, MIT license). lumo-time is at
  1.0.2, unchanged since its original design: stdlib-only verified
  machine clock (epoch/ISO/IANA/DST/weekday) — the machine is the
  time authority, never LLM calendar arithmetic.
- ddgs 9.8.0 field findings documented: PyPI release lacks the
  README-advertised `mcp` extra and `DDGS.extract()`;
  `extract_content` therefore uses a stdlib fetch + HTML-strip
  fallback that auto-upgrades if a future ddgs ships `extract()`.

## Development process note

Versions 0.2.0 through 0.5.0 each correspond to a field observation
from independent testing sessions (a separate QA window probing the
MCP connector live, with results relayed between windows). The
pattern that emerged — worth preserving for anyone extending this —
is: an LLM caller *cannot distinguish* a subtly-broken search tool
from a working one without loud failure banners, tagged attribution,
and metadata; every hardening here exists to make the tool's output
legible to the agent consuming it.
