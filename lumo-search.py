#!/usr/bin/env python3
"""lumo-search.py — a dependency-light MCP stdio search server for Lumo.

Backs onto the `ddgs` metasearch library (DuckDuckGo + Bing + Google +
Brave + others), keyless and free. Implements an "unmetered deep-dive"
search tier for MCP clients.

Tools:
    search_text(query, max_results, region, timelimit, backend)
    search_news(query, max_results, region, timelimit, backend)
    search_images(query, max_results, region)
    search_videos(query, max_results, region)
    search_books(query, max_results)
    extract_content(url, fmt)

Upstream constraints (2026, verify periodically):
    - ddgs scrapes result pages; DuckDuckGo soft-blocks bursts
      (~20-30 req/min prudent ceiling). Errors are surfaced as
      MCP isError payloads with a retry hint, never crashes.
    - The library is published for educational purposes; do not
      treat it as owned infrastructure.

Registration (any MCP client, e.g. Lumo desktop custom connector):
    command: /absolute/path/to/python-with-ddgs
    args:    ["/absolute/path/to/lumo-search.py"]
Use absolute paths: GUI-launched MCP clients do not inherit your
shell PATH.

Stdio transport: newline-delimited JSON-RPC 2.0 on stdin/stdout.
Nothing is written to stdout except protocol messages. Logs and
rate-limit events go to stderr.

Requires: ddgs installed into the launching Python (pip install
ddgs, or a venv — see README for the recommended setup). Server
itself is stdlib-only.
"""

import json
import sys
import time
import logging

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("lumo-search")

SERVER_NAME = "lumo-search"
SERVER_VERSION = "0.6.0"
FALLBACK_PROTOCOL_VERSION = "2024-11-05"
MAX_RESULTS_CAP = 30          # per call; deep dives paginate rather than inflate
DEFAULT_MAX_RESULTS = 10
EXTRACT_MAX_BYTES = 200_000   # default cap; caller can override via max_bytes
EXTRACT_MIN_BYTES = 1_000     # caller-specified floor
EXTRACT_HARD_CAP = 1_000_000  # caller-specified ceiling
RATE_LIMIT_COOLDOWN_SECONDS = 30
SEARCH_HISTORY_LIMIT = 50     # sliding log for debugging burst behaviour
SEARCH_FAILED_PREFIX = (
    "SEARCH FAILED — DO NOT WRITE RESULTS FROM THIS RESPONSE. "
    "Retry or ask the user how to proceed; filling the gap with "
    "invented results is worse than silence.\n\n"
)

REGIONS = ["wt-wt", "us-en", "uk-en", "jp-jp", "tw-tzh", "zh-zh"]
BACKENDS = [
    "auto", "bing", "brave", "duckduckgo", "google", "grokipedia",
    "mojeek", "startpage", "yandex", "yahoo", "wikipedia",
]


class RateLimitTracker:
    """Tracks call outcomes so we can advise the caller on pacing."""

    def __init__(self):
        self.calls = []

    def record(self, tool: str, ok: bool):
        now = time.monotonic()
        self.calls.append((now, tool, ok))
        if len(self.calls) > SEARCH_HISTORY_LIMIT:
            self.calls = self.calls[-SEARCH_HISTORY_LIMIT:]

    def recent_failures(self, window_seconds: float = 300.0) -> int:
        now = time.monotonic()
        return sum(
            1 for ts, _tool, ok in self.calls
            if not ok and (now - ts) < window_seconds
        )

    def calls_last_minute(self) -> int:
        now = time.monotonic()
        return sum(1 for ts, _tool, _ok in self.calls if (now - ts) < 60)


tracker = RateLimitTracker()


def _clean_query(q):
    if not isinstance(q, str) or not q.strip() or len(q) > 500:
        return None
    return q.strip()


def _clean_max_results(n):
    if n is None:
        return DEFAULT_MAX_RESULTS
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        return None
    return min(n, MAX_RESULTS_CAP)


def _clean_region(r):
    if r is None or r == "":
        return "wt-wt"  # worldwide default; no region leakage
    if not isinstance(r, str) or r.lower() not in REGIONS:
        return None
    return r.lower()


def _clean_timelimit(t):
    if t is None or t == "":
        return None
    if not isinstance(t, str) or t not in ("d", "w", "m", "y"):
        return None
    return t


def _clean_backend(b, default="auto"):
    # comma-delimited engine names, e.g. "yandex,google". Free string;
    # ddgs validates upstream and returns its own error if bogus.
    if b is None or b == "":
        return default
    if not isinstance(b, str) or len(b) > 120:
        return None
    names = [x.strip().lower() for x in b.split(",") if x.strip()]
    if not names or any(x not in BACKENDS for x in names):
        return None
    return ",".join(names)


# ---------------------------------------------------------------- ddgs glue

def _pacing_warning() -> str:
    fails = tracker.recent_failures()
    recent_calls = tracker.calls_last_minute()
    if fails >= 3:
        return (
            f"NOTE: {fails} upstream failures in the last 5 minutes. "
            f"DuckDuckGo may be soft-blocking this IP. Recommend waiting "
            f"{RATE_LIMIT_COOLDOWN_SECONDS}s before the next call, and "
            "pacing to <=10 calls/min."
        )
    if recent_calls >= 20:
        return (
            f"NOTE: {recent_calls} calls in the last minute — at the "
            "prudent upstream ceiling. Consider spacing requests."
        )
    return ""


def _run_search(fn_name: str, query: str, **kwargs):
    """Call ddgs with validation and rate-limit-aware error handling.

    Engine isolation: when the tool supports a backend list, each engine
    is called separately and failures are contained — one engine dying
    (0x304 negotiation wobble, rate limit, parsing error) degrades to
    partial results instead of killing the whole call.
    """
    from ddgs import DDGS

    warning = _pacing_warning()
    warn_prefix = warning + "\n\n" if warning else ""

    engines_ok = []
    engines_failed = []
    results = []

    if "backend" in kwargs:
        engines = [e for e in (kwargs.get("backend") or "auto").split(",")
                   if e.strip()]
        with DDGS(timeout=15) as ddgs:
            fn = getattr(ddgs, fn_name)
            for eng in engines:
                try:
                    part = fn(query, **{**kwargs, "backend": eng})
                    for r in (part or []):
                        r["_ddgs_engine"] = eng
                    results.extend(part or [])
                    engines_ok.append(eng)
                    tracker.record(fn_name, True)
                except Exception as exc:
                    engines_failed.append(
                        {"engine": eng, "error": str(exc)[:150]})
                    tracker.record(fn_name, False)
                    log.info("%s failed on engine %s: %s",
                             fn_name, eng, str(exc)[:150])
    else:
        try:
            with DDGS(timeout=15) as ddgs:
                fn = getattr(ddgs, fn_name)
                results = fn(query, **kwargs)
                tracker.record(fn_name, True)
        except Exception as exc:
            tracker.record(fn_name, False)
            msg = str(exc)
            hint = ""
            if "Ratelimit" in type(exc).__name__ or "202" in msg:
                hint = (
                    "Upstream rate limit hit. Wait ~"
                    f"{RATE_LIMIT_COOLDOWN_SECONDS}s, then retry with fewer "
                    "concurrent queries. Backing off is the only fix."
                )
            return None, warn_prefix + SEARCH_FAILED_PREFIX + \
                f"ddgs error ({type(exc).__name__}): {msg}" + (
                "\n\n" + hint if hint else ""
            )

    if not engines_ok and (engines_failed or "backend" in kwargs):
        detail = "; ".join(f"{f['engine']}: {f['error']}"
                           for f in engines_failed) or "no engines attempted"
        return None, warn_prefix + SEARCH_FAILED_PREFIX + \
            f"All engines failed for {fn_name}. Per-engine detail: {detail}"

    # Slim each result: keep lightweight fields, drop image/stat
    # blobs so the payload stays lean.
    keep = ("title", "href", "url", "body", "date", "source",
            "published", "description")
    cap = kwargs.get("max_results", DEFAULT_MAX_RESULTS)
    slim_all = []
    for r in (results or [])[: cap * 2]:
        item = {k: r[k] for k in keep
                if k in r and r[k] is not None}
        # Engine attribution: first engine that served the result.
        # (A duplicate skipped below still credits the first server.)
        if "_ddgs_engine" in r:
            item["engine"] = r["_ddgs_engine"]
        slim_all.append(item)
    # Quality gate: drop hollow shells (no URL — they "look like
    # hits" and poison downstream parsing) and exact duplicates
    # (one upstream engine returns the same title+URL repeatedly).
    slim = []
    seen = set()
    for r in slim_all:
        url = r.get("href") or r.get("url")
        if not url:
            continue
        key = (r.get("title", ""), url)
        if key in seen:
            continue
        seen.add(key)
        slim.append(r)
    # Relevance heuristic (count + domain diversity, NOT semantic):
    # fewer than 5 survivors or fewer than 3 distinct domains
    # among them means thin/off-topic coverage — callers should
    # re-query with a different backend or verify each hit.
    domains = set()
    for r in slim:
        u = (r.get("href") or r.get("url") or "")
        m = u.split("//")[-1].split("/")[0]
        if m:
            domains.add(m.removeprefix("www."))
    relevance = "low" if (len(slim) < 5 or len(domains) < 3) \
        else "ok"
    engine_counts = {}
    for r in slim:
        e = r.get("engine", "?")
        engine_counts[e] = engine_counts.get(e, 0) + 1
    meta = {
        "n_results": len(slim),
        "dropped_empty_or_duplicate": len(slim_all) - len(slim),
        "distinct_domains": len(domains),
        "relevance": relevance,
        "engines_ok": engines_ok,
        "engines_failed": [f["engine"] for f in engines_failed],
        "engine_counts": engine_counts,
        "note": (
            "Coverage is thin or low-diversity — treat individual "
            "hits with skepticism; consider re-querying with an "
            "explicit backend." if relevance == "low" else ""
        ),
    }
    payload = {"results": slim[:cap], "meta": meta}
    return warn_prefix + json.dumps(payload, indent=2,
                                    ensure_ascii=False), None


def _html_to_text(html: str) -> str:
    """Crude stdlib HTML -> text: strip scripts/styles/tags, collapse space.

    Good enough for article-shaped pages; JS-rendered shells will come
    back thin. This is the free-tier fallback, not Tavily.
    """
    import re
    html = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</p>", "\n\n", html)
    html = re.sub(r"(?is)<[^>]+>", " ", html)
    import html as html_mod
    text = html_mod.unescape(html)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _run_extract(url, fmt, max_bytes=None):
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None, "url must start with http:// or https://"
    if fmt is None or fmt == "":
        fmt = "markdown"
    if fmt not in ("markdown", "plain", "html"):
        return None, "fmt must be one of: markdown, plain, html"
    if len(url) > 2048:
        return None, "url too long (>2048 chars)"

    # Caller-supplied cap bounds the RETURNED TEXT (post HTML-stripping),
    # not the raw download — that's what floods a caller's context.
    if max_bytes is None or max_bytes == "":
        max_bytes = EXTRACT_MAX_BYTES
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) \
            or max_bytes < EXTRACT_MIN_BYTES or max_bytes > EXTRACT_HARD_CAP:
        return None, (
            f"max_bytes must be an integer between "
            f"{EXTRACT_MIN_BYTES} and {EXTRACT_HARD_CAP} "
            f"(default {EXTRACT_MAX_BYTES})"
        )

    # Preferred path: ddgs extract (not present in 9.8.0; auto-used on
    # future upgrades).
    ddgs_extract = None
    try:
        from ddgs import DDGS as _DDGS
        ddgs_extract = getattr(_DDGS, "extract", None)
    except ImportError:
        ddgs_extract = None
    if callable(ddgs_extract):
        try:
            result = ddgs_extract(
                _DDGS(),
                url,
                fmt={"markdown": "text_markdown",
                     "plain": "text_plain",
                     "html": "text_rich"}[fmt],
            )
            content = result.get("content")
            if isinstance(content, bytes):
                content = content.decode("utf-8", errors="replace")
            truncated = False
            if content and len(content.encode("utf-8")) > max_bytes:
                content = content.encode("utf-8")[:max_bytes].decode(
                    "utf-8", errors="ignore"
                )
                truncated = True
            payload = {"url": url, "content": content, "truncated": truncated,
                       "max_bytes": max_bytes, "via": "ddgs"}
            return json.dumps(payload, ensure_ascii=False), None
        except Exception:
            pass  # fall through to stdlib path

    # Fallback path: stdlib fetch + crude strip.
    import urllib.request
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(EXTRACT_HARD_CAP * 2)
            if len(raw) > EXTRACT_HARD_CAP * 2:
                truncated_source = True
            else:
                truncated_source = False
            charset = resp.headers.get_content_charset() or "utf-8"
    except Exception as exc:
        return None, f"extract error (urllib): {type(exc).__name__}: {exc}"
    try:
        html_text = raw.decode(charset, errors="replace")
    except LookupError:
        html_text = raw.decode("utf-8", errors="replace")

    if fmt == "html":
        content = html_text
    else:
        content = _html_to_text(html_text)
    truncated = truncated_source or len(content.encode("utf-8")) > max_bytes
    if len(content.encode("utf-8")) > max_bytes:
        content = content.encode("utf-8")[:max_bytes].decode(
            "utf-8", errors="ignore"
        )
    payload = {"url": url, "content": content, "truncated": truncated,
               "max_bytes": max_bytes, "via": "stdlib"}
    return json.dumps(payload, ensure_ascii=False), None


# ------------------------------------------------------------- tool schemas

_COMMON_SEARCH_PROPS = {
    "query": {"type": "string", "description": "Search query (public topics only)"},
    "max_results": {"type": "integer", "description": "1-30, default 10"},
    "region": {"type": "string",
               "description": "wt-wt (world), us-en, uk-en, jp-jp, tw-tzh"},
    "timelimit": {"type": "string",
                  "description": "d=day, w=week, m=month, y=year, omit=all time"},
    "backend": {"type": "string",
                "description": ("comma-delimited: bing, brave, duckduckgo, "
                                "google, mojeek, startpage, yandex, yahoo; "
                                "default auto")},
}

TOOL_DEFINITIONS = [
    {
        "name": "search_text",
        "description": (
            "Web text search via keyless metasearch (DuckDuckGo/Bing/Google/"
            "etc). Returns title/URL/snippet. NOT subject to the built-in "
            "web_search budget — the 'deep dive' tier. Soft "
            "rate-limited upstream: pace to <=10 calls/min, back off on "
            "rate-limit errors. Region defaults to wt-wt (worldwide); use "
            "tw-tzh or jp-jp for Taiwan/Japan locales. Do not include "
            "private context in queries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": _COMMON_SEARCH_PROPS,
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_news",
        "description": (
            "News search via keyless metasearch. Same budget exemption and "
            "rate-limit discipline as search_text. Prefer timelimit=d for "
            "headline checks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": _COMMON_SEARCH_PROPS,
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_images",
        "description": (
            "Image search (title + image/thumbnail/source URLs). Same "
            "discipline. Results are URLs only; images render downstream."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "description": "1-30, default 10"},
                "region": {"type": "string"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_videos",
        "description": (
            "Video search (YouTube etc): title, URL, duration, view counts. "
            "Same discipline."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "description": "1-30, default 10"},
                "region": {"type": "string"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_books",
        "description": "Book search (metadata only). Same discipline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "description": "1-30, default 10"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "extract_content",
        "description": (
            "Fetch one URL's content as markdown/plain/rich text, capped "
            "at 200KB by default. Costs no Tavily credits and no built-in "
            "extract budget. Use when search snippets are insufficient "
            "and the page isn't worth a paid credit. Optional max_bytes "
            "(1KB-1MB) bounds the returned text for context economy on "
            "large pages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http(s) URL to fetch"},
                "fmt": {
                    "type": "string",
                    "description": "markdown | plain | html(rich)",
                    "enum": ["markdown", "plain", "html"],
                },
                "max_bytes": {
                    "type": "integer",
                    "description": (
                        "Bound the returned text (1KB-1MB). Default 200KB. "
                        "Binds the returned text, not the raw download."
                    ),
                },
            },
            "required": ["url"],
            "additionalProperties": False,
        },
    },
]


# ---------------------------------------------------------------- dispatch

def call_tool(name: str, args: dict):
    """Returns (text_payload, error_text)."""
    if name == "search_text":
        query = _clean_query(args.get("query"))
        if query is None:
            return None, "query required (non-empty string, <=500 chars)"
        maxr = _clean_max_results(args.get("max_results"))
        if maxr is None:
            return None, "max_results must be an integer 1-30"
        region = _clean_region(args.get("region"))
        if region is None:
            return None, "region must be one of: " + ", ".join(REGIONS)
        tl = _clean_timelimit(args.get("timelimit"))
        if tl is None and args.get("timelimit") not in (None, ""):
            return None, "timelimit must be d, w, m, or y"
        backend = _clean_backend(args.get("backend"))
        if backend is None:
            return None, "backend must be a comma-delimited list of: " + \
                ", ".join(BACKENDS[1:])
        return _run_search("text", query, max_results=maxr, region=region,
                           timelimit=tl, backend=_clean_backend(
                               args.get("backend"), default="yandex,google"))

    if name == "search_news":
        query = _clean_query(args.get("query"))
        if query is None:
            return None, "query required (non-empty string, <=500 chars)"
        maxr = _clean_max_results(args.get("max_results"))
        if maxr is None:
            return None, "max_results must be an integer 1-30"
        region = _clean_region(args.get("region"))
        if region is None:
            return None, "region must be one of: " + ", ".join(REGIONS)
        tl = _clean_timelimit(args.get("timelimit"))
        if tl is None and args.get("timelimit") not in (None, ""):
            return None, "timelimit must be d, w, or m for news"
        backend = _clean_backend(args.get("backend"))
        if backend is None:
            return None, "backend must be a comma-delimited list of: " + \
                ", ".join(BACKENDS[1:])
        return _run_search("news", query, max_results=maxr, region=region,
                           timelimit=tl, backend=_clean_backend(
                               args.get("backend"), default="bing,yahoo"))

    if name == "search_images":
        query = _clean_query(args.get("query"))
        if query is None:
            return None, "query required"
        maxr = _clean_max_results(args.get("max_results"))
        if maxr is None:
            return None, "max_results must be an integer 1-30"
        region = _clean_region(args.get("region"))
        if region is None:
            return None, "region must be one of: " + ", ".join(REGIONS)
        return _run_search("images", query, max_results=maxr, region=region)

    if name == "search_videos":
        query = _clean_query(args.get("query"))
        if query is None:
            return None, "query required"
        maxr = _clean_max_results(args.get("max_results"))
        if maxr is None:
            return None, "max_results must be an integer 1-30"
        region = _clean_region(args.get("region"))
        if region is None:
            return None, "region must be one of: " + ", ".join(REGIONS)
        return _run_search("videos", query, max_results=maxr, region=region)

    if name == "search_books":
        query = _clean_query(args.get("query"))
        if query is None:
            return None, "query required"
        maxr = _clean_max_results(args.get("max_results"))
        if maxr is None:
            return None, "max_results must be an integer 1-30"
        return _run_search("books", query, max_results=maxr)

    if name == "extract_content":
        return _run_extract(args.get("url"), args.get("fmt"),
                            args.get("max_bytes"))

    return None, f"Unknown tool: {name}"


def handle(request: dict, requested_protocol: str) -> dict:
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params", {}) or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "protocolVersion": requested_protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Keyless web search tier ('deep dive' tier). Tools are "
                    "outside the built-in web_search budget but upstream "
                    "rate-limited: pace ~10 calls/min, back off on errors. "
                    "Never include private context in queries. Rate-limit "
                    "warnings are prepended to results when pacing looks "
                    "risky."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id,
                "result": {"tools": TOOL_DEFINITIONS}}

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        if not isinstance(args, dict):
            return {
                "jsonrpc": "2.0", "id": req_id,
                "result": {
                    "content": [{"type": "text",
                                 "text": "arguments must be an object"}],
                    "isError": True,
                },
            }
        payload, error = call_tool(name, args)
        if error is not None:
            log.warning("tool %s error: %s", name, error[:200])
            return {
                "jsonrpc": "2.0", "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": error}],
                    "isError": True,
                },
            }
        return {
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "content": [{"type": "text", "text": payload}],
                "isError": False,
            },
        }

    return make_error(-32601, f"Method not found: {method}", req_id)


def make_error(code: int, message: str, req_id=None) -> dict:
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": code, "message": message}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue

        requested_protocol = FALLBACK_PROTOCOL_VERSION
        if message.get("method") == "initialize":
            requested_protocol = (
                (message.get("params") or {}).get(
                    "protocolVersion", FALLBACK_PROTOCOL_VERSION
                )
            )

        if "id" not in message:
            continue

        try:
            response = handle(message, requested_protocol)
        except Exception as exc:
            response = make_error(-32603, f"Internal error: {exc}",
                                  message.get("id"))

        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
