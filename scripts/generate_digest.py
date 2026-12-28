#!/usr/bin/env python3
"""Zero-dependency RSS/Atom aggregator and static HTML generator for Daily Tech & Gaming Digest."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import html
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

USER_AGENT = "DailyTechGamingDigest/1.0 (+https://github.com/acejoker93/daily-tech-gaming-digest)"
ATOM_NS = "{http://www.w3.org/2005/Atom}"
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}"
DC_NS = "{http://purl.org/dc/elements/1.1/}"

TRACKING_PARAM_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "ref", "yclid")

ITALIAN_MONTHS = (
    "",
    "gennaio",
    "febbraio",
    "marzo",
    "aprile",
    "maggio",
    "giugno",
    "luglio",
    "agosto",
    "settembre",
    "ottobre",
    "novembre",
    "dicembre",
)

ITALIAN_WEEKDAYS = (
    "Lunedì",
    "Martedì",
    "Mercoledì",
    "Giovedì",
    "Venerdì",
    "Sabato",
    "Domenica",
)

HTML_TAG_RE = re.compile(r"<[^>]+>", re.DOTALL)
WHITESPACE_RE = re.compile(r"\s+")
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)


def sanitize_url(url: str | None) -> str | None:
    """Allow only absolute http/https URLs with a non-empty host."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return urllib.parse.urlunsplit(parsed)


def clean_text(raw: str | None, max_len: int = 190) -> str:
    """Strip HTML tags/entities, normalize whitespace, and truncate cleanly on a word boundary."""
    if not raw or not isinstance(raw, str):
        return ""
    text = raw.replace("<![CDATA[", "").replace("]]>", "")
    # First unescape in case the feed double-encoded tags (e.g. &lt;p&gt;).
    text = html.unescape(text)
    text = SCRIPT_STYLE_RE.sub(" ", text)
    text = HTML_TAG_RE.sub(" ", text)
    # Second unescape handles remaining entities exposed after tag removal.
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    if max_len > 0 and len(text) > max_len:
        truncated = text[: max_len - 1].rstrip()
        if " " in truncated:
            truncated = truncated.rsplit(" ", 1)[0].rstrip(" ,;:-.")
        return f"{truncated}…"
    return text


def parse_date(date_str: str | None) -> datetime | None:
    """Parse RFC 2822 or ISO 8601 date strings and normalize to timezone-aware UTC datetime."""
    if not date_str or not isinstance(date_str, str):
        return None
    raw = date_str.strip()
    if not raw:
        return None

    # Try RFC 2822 first (standard for RSS 2.0 pubDate).
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    # Try ISO 8601 (standard for Atom published/updated and dc:date).
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _normalize_url_for_dedupe(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    query_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith(TRACKING_PARAM_PREFIXES)
    ]
    query_pairs.sort()
    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower().removeprefix("www."),
            path,
            urllib.parse.urlencode(query_pairs),
            "",
        )
    )


def _normalize_title_for_dedupe(title: str) -> str:
    return NON_ALNUM_RE.sub(" ", title.lower()).strip()


def _first_text(element: ET.Element, tags: tuple[str, ...]) -> str | None:
    for tag in tags:
        child = element.find(tag)
        if child is not None and child.text and child.text.strip():
            return child.text
    return None


def _extract_atom_link(entry: ET.Element) -> str | None:
    links = entry.findall(f"{ATOM_NS}link")
    fallback: str | None = None
    for link in links:
        href = link.attrib.get("href")
        rel = link.attrib.get("rel", "alternate").lower()
        sanitized = sanitize_url(href)
        if not sanitized:
            continue
        if rel == "alternate":
            return sanitized
        if fallback is None:
            fallback = sanitized
    if fallback:
        return fallback
    return sanitize_url(_first_text(entry, (f"{ATOM_NS}id",)))


def _make_item(
    title: str,
    url: str,
    summary: str,
    dt: datetime | None,
    feed_cfg: dict,
) -> dict:
    item_id = hashlib.sha256(f"{_normalize_url_for_dedupe(url)}|{title}".encode("utf-8")).hexdigest()[:12]
    return {
        "id": item_id,
        "title": title,
        "url": url,
        "summary": summary,
        "source": str(feed_cfg["name"]),
        "category": str(feed_cfg["category"]),
        "lang": str(feed_cfg.get("lang", "EN")).upper(),
        "published_iso": dt.isoformat() if dt else None,
        "published_ts": int(dt.timestamp()) if dt else None,
    }


def parse_feed_xml(xml_bytes: bytes, feed_cfg: dict) -> list[dict]:
    """Parse RSS 2.0 or Atom XML bytes into normalized article dictionaries."""
    if not xml_bytes:
        return []
    text_bytes = xml_bytes.lstrip()
    try:
        root = ET.fromstring(text_bytes)
    except ET.ParseError:
        # Retry stripping invalid XML control chars.
        decoded = text_bytes.decode("utf-8", errors="replace")
        decoded = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", decoded)
        root = ET.fromstring(decoded.encode("utf-8"))

    max_items = int(feed_cfg.get("max_items", 8))
    items: list[dict] = []

    rss_items = root.findall(".//item")
    if rss_items:
        for node in rss_items:
            raw_title = _first_text(node, ("title",))
            raw_link = _first_text(node, ("link", "guid"))
            title = clean_text(raw_title, max_len=160)
            url = sanitize_url(raw_link)
            if not title or not url:
                continue
            raw_summary = _first_text(node, ("description", f"{CONTENT_NS}encoded"))
            summary = clean_text(raw_summary, max_len=190)
            raw_date = _first_text(node, ("pubDate", f"{DC_NS}date", "updated", "published"))
            dt = parse_date(raw_date)
            items.append(_make_item(title, url, summary, dt, feed_cfg))
            if len(items) >= max_items:
                break
        return items

    atom_entries = root.findall(f".//{ATOM_NS}entry")
    for entry in atom_entries:
        raw_title = _first_text(entry, (f"{ATOM_NS}title",))
        url = _extract_atom_link(entry)
        title = clean_text(raw_title, max_len=160)
        if not title or not url:
            continue
        raw_summary = _first_text(entry, (f"{ATOM_NS}summary", f"{ATOM_NS}content"))
        summary = clean_text(raw_summary, max_len=190)
        raw_date = _first_text(entry, (f"{ATOM_NS}published", f"{ATOM_NS}updated"))
        dt = parse_date(raw_date)
        items.append(_make_item(title, url, summary, dt, feed_cfg))
        if len(items) >= max_items:
            break
    return items


def fetch_feed(feed_cfg: dict, timeout: int = 12) -> tuple[dict, list[dict], str | None]:
    """Fetch and parse a single RSS/Atom feed, returning (feed_cfg, items, error_message)."""
    url = sanitize_url(feed_cfg.get("url"))
    if not url:
        return feed_cfg, [], "URL non valido"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read()
        items = parse_feed_xml(data, feed_cfg)
        return feed_cfg, items, None
    except urllib.error.HTTPError as exc:
        return feed_cfg, [], f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return feed_cfg, [], f"Errore rete: {exc.reason}"
    except ET.ParseError as exc:
        return feed_cfg, [], f"XML non valido: {exc}"
    except Exception as exc:  # pragma: no cover - defensive fallback
        return feed_cfg, [], str(exc)


def dedupe_and_sort(items: list[dict]) -> list[dict]:
    """Deduplicate by normalized URL and title, then sort newest first (missing timestamps last)."""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    unique: list[dict] = []

    # Sort first so if duplicates exist we keep the one with the newest timestamp (or richer summary).
    prelim = sorted(
        items,
        key=lambda x: (
            1 if x.get("published_ts") is not None else 0,
            x.get("published_ts") or 0,
            len(x.get("summary") or ""),
        ),
        reverse=True,
    )

    for item in prelim:
        url = item.get("url", "")
        title = item.get("title", "")
        norm_url = _normalize_url_for_dedupe(url) if url else ""
        norm_title = _normalize_title_for_dedupe(title) if title else ""
        if (norm_url and norm_url in seen_urls) or (norm_title and norm_title in seen_titles):
            continue
        if norm_url:
            seen_urls.add(norm_url)
        if norm_title:
            seen_titles.add(norm_title)
        unique.append(item)

    return sorted(
        unique,
        key=lambda x: (
            1 if x.get("published_ts") is not None else 0,
            x.get("published_ts") or 0,
        ),
        reverse=True,
    )


def format_italian_datetime(dt: datetime, tz_name: str = "Europe/Rome") -> str:
    """Format a datetime in Italian like 'Lunedì 28 dicembre 2026, 07:05'."""
    local_dt = dt.astimezone(ZoneInfo(tz_name))
    weekday = ITALIAN_WEEKDAYS[local_dt.weekday()]
    month = ITALIAN_MONTHS[local_dt.month]
    return f"{weekday} {local_dt.day} {month} {local_dt.year}, {local_dt:%H:%M}"


def _safe_json_for_script(payload: dict) -> str:
    """Serialize JSON safely for embedding inside a <script type='application/json'> element."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_html(digest_payload: dict) -> str:
    """Render a self-contained, responsive dark/light Italian editorial HTML page."""
    title = html.escape(str(digest_payload.get("title", "Daily Pulse — Tech, AI & Gaming")))
    subtitle = html.escape(
        str(digest_payload.get("subtitle", "Rassegna giornaliera automatica"))
    )
    generated_label = html.escape(str(digest_payload.get("generated_label", "")))
    repo_url = sanitize_url(digest_payload.get("repo_url")) or "https://github.com/acejoker93/daily-tech-gaming-digest"
    repo_url_esc = html.escape(repo_url, quote=True)
    safe_json = _safe_json_for_script(digest_payload)

    stats = digest_payload.get("stats", {})
    total_articles = int(stats.get("total_articles", len(digest_payload.get("items", []))))
    sources_ok = int(stats.get("sources_ok", 0))
    sources_total = int(stats.get("sources_total", 0))

    return f"""<!DOCTYPE html>
<html lang="it" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="{subtitle}">
  <meta name="color-scheme" content="dark light">
  <title>{title}</title>
  <style>
    :root {{
      --bg: #0b0e14;
      --bg-elev: #121722;
      --bg-card: #151b28;
      --bg-card-hover: #1a2233;
      --border: rgba(148, 163, 184, 0.16);
      --border-strong: rgba(148, 163, 184, 0.28);
      --text: #e8edf5;
      --text-muted: #9aa6ba;
      --text-subtle: #6e7b91;
      --accent: #6366f1;
      --accent-soft: rgba(99, 102, 241, 0.16);
      --tech-bg: rgba(56, 189, 248, 0.14);
      --tech-fg: #38bdf8;
      --tech-border: rgba(56, 189, 248, 0.3);
      --gaming-bg: rgba(52, 211, 153, 0.14);
      --gaming-fg: #34d399;
      --gaming-border: rgba(52, 211, 153, 0.3);
      --star: #f59e0b;
      --ok-bg: rgba(16, 185, 129, 0.14);
      --ok-fg: #34d399;
      --warn-bg: rgba(245, 158, 11, 0.14);
      --warn-fg: #fbbf24;
      --shadow: 0 12px 32px rgba(0, 0, 0, 0.32);
      --radius: 16px;
      --radius-sm: 10px;
      --grad-a: rgba(99, 102, 241, 0.18);
      --grad-b: rgba(16, 185, 129, 0.12);
    }}

    html[data-theme="light"] {{
      --bg: #f4f6fa;
      --bg-elev: #ffffff;
      --bg-card: #ffffff;
      --bg-card-hover: #f9fbff;
      --border: rgba(15, 23, 42, 0.1);
      --border-strong: rgba(15, 23, 42, 0.2);
      --text: #0f172a;
      --text-muted: #475569;
      --text-subtle: #64748b;
      --accent: #4f46e5;
      --accent-soft: rgba(79, 70, 229, 0.12);
      --tech-bg: rgba(2, 132, 199, 0.1);
      --tech-fg: #0369a1;
      --tech-border: rgba(2, 132, 199, 0.24);
      --gaming-bg: rgba(5, 150, 105, 0.1);
      --gaming-fg: #047857;
      --gaming-border: rgba(5, 150, 105, 0.24);
      --star: #d97706;
      --ok-bg: rgba(5, 150, 105, 0.1);
      --ok-fg: #047857;
      --warn-bg: rgba(217, 119, 6, 0.12);
      --warn-fg: #b45309;
      --shadow: 0 10px 26px rgba(15, 23, 42, 0.08);
      --grad-a: rgba(79, 70, 229, 0.09);
      --grad-b: rgba(5, 150, 105, 0.07);
    }}

    * {{
      box-sizing: border-box;
    }}

    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, "Helvetica Neue", Arial, sans-serif;
      background:
        radial-gradient(900px 420px at 8% -10%, var(--grad-a), transparent 60%),
        radial-gradient(800px 380px at 92% -5%, var(--grad-b), transparent 55%),
        var(--bg);
      color: var(--text);
      line-height: 1.5;
      min-height: 100vh;
      -webkit-font-smoothing: antialiased;
    }}

    .container {{
      max-width: 1220px;
      margin: 0 auto;
      padding: 28px 20px 56px;
    }}

    header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-start;
      gap: 18px;
      margin-bottom: 24px;
      padding-bottom: 22px;
      border-bottom: 1px solid var(--border);
    }}

    .brand {{
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-width: 680px;
    }}

    .eyebrow {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 12px;
      font-weight: 600;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--text-muted);
    }}

    .pulse-dot {{
      width: 8px;
      height: 8px;
      border-radius: 999px;
      background: #10b981;
      box-shadow: 0 0 0 4px rgba(16, 185, 129, 0.22);
    }}

    h1 {{
      margin: 0;
      font-size: clamp(26px, 4vw, 38px);
      line-height: 1.12;
      letter-spacing: -0.025em;
    }}

    .subtitle {{
      margin: 0;
      font-size: 15px;
      color: var(--text-muted);
    }}

    .meta-row {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin-top: 6px;
      font-size: 13px;
      color: var(--text-subtle);
    }}

    .meta-chip {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--bg-elev);
      border: 1px solid var(--border);
      color: var(--text-muted);
      font-size: 12.5px;
      font-weight: 500;
    }}

    .meta-chip.ok {{
      background: var(--ok-bg);
      color: var(--ok-fg);
      border-color: transparent;
    }}

    .meta-chip.warn {{
      background: var(--warn-bg);
      color: var(--warn-fg);
      border-color: transparent;
    }}

    .header-actions {{
      display: flex;
      align-items: center;
      gap: 10px;
    }}

    .icon-btn {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      height: 38px;
      padding: 0 14px;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border);
      background: var(--bg-elev);
      color: var(--text);
      font-size: 13.5px;
      font-weight: 500;
      text-decoration: none;
      cursor: pointer;
      transition: background 0.16s ease, border-color 0.16s ease, transform 0.16s ease;
    }}

    .icon-btn:hover {{
      background: var(--bg-card-hover);
      border-color: var(--border-strong);
      transform: translateY(-1px);
    }}

    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 18px;
      padding: 12px;
      border-radius: var(--radius);
      background: var(--bg-elev);
      border: 1px solid var(--border);
    }}

    .tabs {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }}

    .tab-btn {{
      display: inline-flex;
      align-items: center;
      gap: 7px;
      border: 1px solid transparent;
      background: transparent;
      color: var(--text-muted);
      padding: 8px 13px;
      border-radius: var(--radius-sm);
      font-size: 13.5px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }}

    .tab-btn:hover {{
      color: var(--text);
      background: var(--bg-card-hover);
    }}

    .tab-btn.active {{
      background: var(--accent-soft);
      color: var(--text);
      border-color: var(--accent);
    }}

    .badge-count {{
      font-size: 11.5px;
      font-weight: 700;
      padding: 1px 7px;
      border-radius: 999px;
      background: var(--bg);
      color: var(--text-muted);
    }}

    .tab-btn.active .badge-count {{
      background: var(--accent);
      color: #ffffff;
    }}

    .controls-right {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      flex: 1 1 320px;
      justify-content: flex-end;
    }}

    .lang-group {{
      display: inline-flex;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border);
      background: var(--bg);
      padding: 2px;
    }}

    .lang-btn {{
      border: 0;
      background: transparent;
      color: var(--text-muted);
      font-size: 12.5px;
      font-weight: 600;
      padding: 6px 10px;
      border-radius: 8px;
      cursor: pointer;
      transition: all 0.15s ease;
    }}

    .lang-btn.active {{
      background: var(--bg-elev);
      color: var(--text);
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.22);
    }}

    .search-wrap {{
      position: relative;
      flex: 1 1 200px;
      max-width: 280px;
    }}

    .search-input {{
      width: 100%;
      height: 36px;
      border-radius: var(--radius-sm);
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      padding: 0 36px 0 12px;
      font-size: 13.5px;
      outline: none;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }}

    .search-input::placeholder {{
      color: var(--text-subtle);
    }}

    .search-input:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft);
    }}

    .search-kbd {{
      position: absolute;
      right: 10px;
      top: 50%;
      transform: translateY(-50%);
      font-size: 11px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 5px;
      border: 1px solid var(--border);
      color: var(--text-subtle);
      pointer-events: none;
    }}

    .results-info {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 13px;
      color: var(--text-muted);
      margin-bottom: 14px;
      padding: 0 2px;
    }}

    .grid {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 16px;
    }}

    @media (max-width: 980px) {{
      .grid {{
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }}
    }}

    @media (max-width: 640px) {{
      .container {{
        padding: 18px 14px 40px;
      }}
      .grid {{
        grid-template-columns: 1fr;
      }}
      .controls-right {{
        justify-content: stretch;
      }}
      .search-wrap {{
        max-width: none;
      }}
    }}

    .card {{
      display: flex;
      flex-direction: column;
      gap: 12px;
      padding: 18px;
      border-radius: var(--radius);
      background: var(--bg-card);
      border: 1px solid var(--border);
      transition: transform 0.16s ease, border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
    }}

    .card:hover {{
      transform: translateY(-2px);
      border-color: var(--border-strong);
      background: var(--bg-card-hover);
      box-shadow: var(--shadow);
    }}

    .card-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }}

    .pills {{
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }}

    .cat-pill {{
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.03em;
      text-transform: uppercase;
      padding: 3px 9px;
      border-radius: 999px;
      border: 1px solid transparent;
    }}

    .cat-pill.tech {{
      background: var(--tech-bg);
      color: var(--tech-fg);
      border-color: var(--tech-border);
    }}

    .cat-pill.gaming {{
      background: var(--gaming-bg);
      color: var(--gaming-fg);
      border-color: var(--gaming-border);
    }}

    .lang-pill {{
      font-size: 10.5px;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 6px;
      border: 1px solid var(--border);
      color: var(--text-muted);
      background: var(--bg);
    }}

    .star-btn {{
      border: 1px solid var(--border);
      background: transparent;
      color: var(--text-subtle);
      width: 30px;
      height: 30px;
      border-radius: 8px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 15px;
      line-height: 1;
      transition: all 0.14s ease;
      flex-shrink: 0;
    }}

    .star-btn:hover {{
      border-color: var(--star);
      color: var(--star);
    }}

    .star-btn.saved {{
      border-color: var(--star);
      color: var(--star);
      background: rgba(245, 158, 11, 0.12);
    }}

    .card-title {{
      margin: 0;
      font-size: 16.5px;
      line-height: 1.35;
      letter-spacing: -0.01em;
      font-weight: 700;
    }}

    .card-title a {{
      color: var(--text);
      text-decoration: none;
    }}

    .card-title a:hover {{
      color: var(--accent);
      text-decoration: underline;
      text-underline-offset: 3px;
    }}

    .card-summary {{
      margin: 0;
      font-size: 13.7px;
      color: var(--text-muted);
      line-height: 1.55;
      flex: 1;
    }}

    .card-footer {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 12.5px;
      color: var(--text-subtle);
    }}

    .source-name {{
      font-weight: 600;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}

    .rel-time {{
      white-space: nowrap;
      flex-shrink: 0;
    }}

    .empty {{
      grid-column: 1 / -1;
      text-align: center;
      padding: 56px 24px;
      border-radius: var(--radius);
      border: 1px dashed var(--border-strong);
      background: var(--bg-elev);
      color: var(--text-muted);
    }}

    .empty h2 {{
      margin: 0 0 8px;
      font-size: 19px;
      color: var(--text);
    }}

    .empty p {{
      margin: 0;
      font-size: 14px;
    }}

    footer {{
      margin-top: 40px;
      padding-top: 20px;
      border-top: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      font-size: 13px;
      color: var(--text-subtle);
    }}

    footer a {{
      color: var(--text-muted);
      text-decoration: none;
      font-weight: 500;
    }}

    footer a:hover {{
      color: var(--accent);
      text-decoration: underline;
    }}

    .sources-details {{
      margin-top: 16px;
      background: var(--bg-elev);
      border: 1px solid var(--border);
      border-radius: var(--radius-sm);
      padding: 10px 14px;
      font-size: 12.5px;
      color: var(--text-muted);
    }}

    .sources-details summary {{
      cursor: pointer;
      font-weight: 600;
      color: var(--text);
    }}

    .sources-list {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 10px;
    }}

    .source-tag {{
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      border: 1px solid var(--border);
      background: var(--bg);
    }}

    .source-tag.ok {{
      color: var(--ok-fg);
      border-color: var(--gaming-border);
    }}

    .source-tag.err {{
      color: var(--warn-fg);
      border-color: rgba(245, 158, 11, 0.35);
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="brand">
        <span class="eyebrow"><span class="pulse-dot"></span>Rassegna automatica · GitHub Actions</span>
        <h1>{title}</h1>
        <p class="subtitle">{subtitle}</p>
        <div class="meta-row">
          <span class="meta-chip" id="updated-chip">Aggiornato: {generated_label}</span>
          <span class="meta-chip" id="articles-chip">{total_articles} articoli</span>
          <span class="meta-chip {'ok' if sources_ok == sources_total else 'warn'}" id="health-chip">
            Fonti attive: {sources_ok}/{sources_total}
          </span>
        </div>
      </div>
      <div class="header-actions">
        <button type="button" class="icon-btn" id="theme-toggle" aria-label="Cambia tema chiaro o scuro">
          <span id="theme-icon">☀️</span>
          <span id="theme-label">Chiaro</span>
        </button>
        <a class="icon-btn" href="{repo_url_esc}" target="_blank" rel="noopener noreferrer">
          <span>GitHub</span>
          <span aria-hidden="true">↗</span>
        </a>
      </div>
    </header>

    <section class="toolbar" aria-label="Filtri rassegna">
      <div class="tabs" role="tablist" aria-label="Categorie">
        <button type="button" class="tab-btn active" data-category="all" role="tab" aria-selected="true">
          Tutti <span class="badge-count" id="count-all">0</span>
        </button>
        <button type="button" class="tab-btn" data-category="tech" role="tab" aria-selected="false">
          Tech &amp; AI <span class="badge-count" id="count-tech">0</span>
        </button>
        <button type="button" class="tab-btn" data-category="gaming" role="tab" aria-selected="false">
          Gaming <span class="badge-count" id="count-gaming">0</span>
        </button>
        <button type="button" class="tab-btn" data-category="saved" role="tab" aria-selected="false">
          Salvati ★ <span class="badge-count" id="count-saved">0</span>
        </button>
      </div>

      <div class="controls-right">
        <div class="lang-group" role="group" aria-label="Filtro lingua">
          <button type="button" class="lang-btn active" data-lang="ALL">Tutte</button>
          <button type="button" class="lang-btn" data-lang="IT">IT</button>
          <button type="button" class="lang-btn" data-lang="EN">EN</button>
        </div>
        <div class="search-wrap">
          <input
            id="search-input"
            class="search-input"
            type="search"
            placeholder="Cerca notizie o fonti..."
            autocomplete="off"
            aria-label="Cerca notizie o fonti"
          >
          <span class="search-kbd" aria-hidden="true">/</span>
        </div>
      </div>
    </section>

    <div class="results-info">
      <span id="results-count">Caricamento articoli...</span>
      <span id="hint-text">Premi <strong>/</strong> per cercare · clicca <strong>★</strong> per salvare in locale</span>
    </div>

    <main class="grid" id="cards-grid" aria-live="polite"></main>

    <details class="sources-details" id="sources-details">
      <summary>Stato delle fonti ({sources_ok}/{sources_total} attive)</summary>
      <div class="sources-list" id="sources-list"></div>
    </details>

    <footer>
      <span>Generato automaticamente ogni mattina con Python &amp; GitHub Actions · Zero dipendenze</span>
      <span><a href="{repo_url_esc}" target="_blank" rel="noopener noreferrer">Personalizza le fonti su GitHub ↗</a></span>
    </footer>
  </div>

  <script id="digest-data" type="application/json">{safe_json}</script>
  <script>
    (() => {{
      const STORAGE_THEME = "daily_digest_theme_v1";
      const STORAGE_SAVED = "daily_digest_saved_v1";

      const rawData = document.getElementById("digest-data").textContent;
      const data = JSON.parse(rawData);
      const items = Array.isArray(data.items) ? data.items : [];
      const categories = data.categories || {{ tech: {{ label: "Tech & AI" }}, gaming: {{ label: "Gaming" }} }};
      const sources = Array.isArray(data.sources) ? data.sources : [];

      const state = {{
        category: "all",
        lang: "ALL",
        query: "",
        saved: new Set()
      }};

      function loadSaved() {{
        try {{
          const parsed = JSON.parse(localStorage.getItem(STORAGE_SAVED) || "[]");
          if (Array.isArray(parsed)) {{
            state.saved = new Set(parsed);
          }}
        }} catch (_err) {{
          state.saved = new Set();
        }}
      }}

      function persistSaved() {{
        try {{
          localStorage.setItem(STORAGE_SAVED, JSON.stringify(Array.from(state.saved)));
        }} catch (_err) {{
          // Ignore storage errors (private mode / sandboxed preview).
        }}
      }}

      function applyTheme(theme) {{
        const next = theme === "light" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", next);
        const icon = document.getElementById("theme-icon");
        const label = document.getElementById("theme-label");
        if (next === "light") {{
          icon.textContent = "🌙";
          label.textContent = "Scuro";
        }} else {{
          icon.textContent = "☀️";
          label.textContent = "Chiaro";
        }}
        try {{
          localStorage.setItem(STORAGE_THEME, next);
        }} catch (_err) {{
          // Ignore storage errors.
        }}
      }}

      function initTheme() {{
        let initial = "dark";
        try {{
          const stored = localStorage.getItem(STORAGE_THEME);
          if (stored === "light" || stored === "dark") {{
            initial = stored;
          }}
        }} catch (_err) {{
          initial = "dark";
        }}
        applyTheme(initial);
      }}

      function formatRelativeTime(tsSeconds) {{
        if (!tsSeconds) return "Oggi";
        const nowSec = Math.floor(Date.now() / 1000);
        const diff = Math.max(0, nowSec - tsSeconds);
        if (diff < 60) return "Adesso";
        const mins = Math.floor(diff / 60);
        if (mins < 60) return mins === 1 ? "1 min fa" : `${{mins}} min fa`;
        const hours = Math.floor(mins / 60);
        if (hours < 24) return hours === 1 ? "1 ora fa" : `${{hours}} ore fa`;
        const days = Math.floor(hours / 24);
        if (days === 1) return "Ieri";
        if (days < 7) return `${{days}} giorni fa`;
        const d = new Date(tsSeconds * 1000);
        return d.toLocaleDateString("it-IT", {{ day: "numeric", month: "short" }});
      }}

      function updateCounts() {{
        const techCount = items.filter((it) => it.category === "tech").length;
        const gamingCount = items.filter((it) => it.category === "gaming").length;
        const savedCount = items.filter((it) => state.saved.has(it.id)).length;
        document.getElementById("count-all").textContent = String(items.length);
        document.getElementById("count-tech").textContent = String(techCount);
        document.getElementById("count-gaming").textContent = String(gamingCount);
        document.getElementById("count-saved").textContent = String(savedCount);
      }}

      function renderSources() {{
        const list = document.getElementById("sources-list");
        list.textContent = "";
        for (const src of sources) {{
          const tag = document.createElement("span");
          tag.className = `source-tag ${{src.ok ? "ok" : "err"}}`;
          const countLabel = src.ok ? `${{src.count}} news` : (src.error || "errore");
          tag.textContent = `${{src.name}} (${{src.lang}}) · ${{countLabel}}`;
          list.appendChild(tag);
        }}
      }}

      function matchesFilters(item) {{
        if (state.category === "saved") {{
          if (!state.saved.has(item.id)) return false;
        }} else if (state.category !== "all" && item.category !== state.category) {{
          return false;
        }}
        if (state.lang !== "ALL" && item.lang !== state.lang) {{
          return false;
        }}
        if (state.query) {{
          const hay = `${{item.title}} ${{item.summary}} ${{item.source}}`.toLowerCase();
          if (!hay.includes(state.query)) return false;
        }}
        return true;
      }}

      function createCard(item) {{
        const card = document.createElement("article");
        card.className = "card";

        const top = document.createElement("div");
        top.className = "card-top";

        const pills = document.createElement("div");
        pills.className = "pills";

        const catPill = document.createElement("span");
        const safeCat = item.category === "gaming" ? "gaming" : "tech";
        catPill.className = `cat-pill ${{safeCat}}`;
        catPill.textContent = (categories[item.category] && categories[item.category].label) || item.category;
        pills.appendChild(catPill);

        const langPill = document.createElement("span");
        langPill.className = "lang-pill";
        langPill.textContent = item.lang || "EN";
        pills.appendChild(langPill);

        const isSaved = state.saved.has(item.id);
        const starBtn = document.createElement("button");
        starBtn.type = "button";
        starBtn.className = `star-btn${{isSaved ? " saved" : ""}}`;
        starBtn.setAttribute("aria-label", isSaved ? "Rimuovi dai salvati" : "Salva articolo");
        starBtn.setAttribute("aria-pressed", isSaved ? "true" : "false");
        starBtn.title = isSaved ? "Rimuovi dai salvati" : "Salva articolo";
        starBtn.textContent = isSaved ? "★" : "☆";
        starBtn.addEventListener("click", () => {{
          if (state.saved.has(item.id)) {{
            state.saved.delete(item.id);
          }} else {{
            state.saved.add(item.id);
          }}
          persistSaved();
          updateCounts();
          renderCards();
        }});

        top.appendChild(pills);
        top.appendChild(starBtn);
        card.appendChild(top);

        const h2 = document.createElement("h2");
        h2.className = "card-title";
        const link = document.createElement("a");
        link.href = item.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = item.title;
        h2.appendChild(link);
        card.appendChild(h2);

        if (item.summary) {{
          const summary = document.createElement("p");
          summary.className = "card-summary";
          summary.textContent = item.summary;
          card.appendChild(summary);
        }}

        const footer = document.createElement("div");
        footer.className = "card-footer";
        const source = document.createElement("span");
        source.className = "source-name";
        source.textContent = item.source;
        const time = document.createElement("span");
        time.className = "rel-time";
        time.textContent = formatRelativeTime(item.published_ts);
        if (item.published_iso) {{
          time.title = new Date(item.published_iso).toLocaleString("it-IT");
        }}
        footer.appendChild(source);
        footer.appendChild(time);
        card.appendChild(footer);

        return card;
      }}

      function renderCards() {{
        const grid = document.getElementById("cards-grid");
        grid.textContent = "";
        const filtered = items.filter(matchesFilters);

        const resultsCount = document.getElementById("results-count");
        resultsCount.textContent = filtered.length === 1
          ? "1 notizia mostrata"
          : `${{filtered.length}} notizie mostrate`;

        if (filtered.length === 0) {{
          const empty = document.createElement("div");
          empty.className = "empty";
          const h2 = document.createElement("h2");
          h2.textContent = state.category === "saved"
            ? "Nessun articolo salvato"
            : "Nessun risultato trovato";
          const p = document.createElement("p");
          p.textContent = state.category === "saved"
            ? "Clicca sulla stellina ☆ in alto a destra di una card per ritrovarla qui."
            : "Prova a cambiare categoria, lingua o parola chiave.";
          empty.appendChild(h2);
          empty.appendChild(p);
          grid.appendChild(empty);
          return;
        }}

        const frag = document.createDocumentFragment();
        for (const item of filtered) {{
          frag.appendChild(createCard(item));
        }}
        grid.appendChild(frag);
      }}

      document.getElementById("theme-toggle").addEventListener("click", () => {{
        const current = document.documentElement.getAttribute("data-theme") || "dark";
        applyTheme(current === "dark" ? "light" : "dark");
      }});

      for (const btn of document.querySelectorAll(".tab-btn")) {{
        btn.addEventListener("click", () => {{
          for (const other of document.querySelectorAll(".tab-btn")) {{
            other.classList.remove("active");
            other.setAttribute("aria-selected", "false");
          }}
          btn.classList.add("active");
          btn.setAttribute("aria-selected", "true");
          state.category = btn.getAttribute("data-category") || "all";
          renderCards();
        }});
      }}

      for (const btn of document.querySelectorAll(".lang-btn")) {{
        btn.addEventListener("click", () => {{
          for (const other of document.querySelectorAll(".lang-btn")) {{
            other.classList.remove("active");
          }}
          btn.classList.add("active");
          state.lang = btn.getAttribute("data-lang") || "ALL";
          renderCards();
        }});
      }}

      const searchInput = document.getElementById("search-input");
      searchInput.addEventListener("input", () => {{
        state.query = searchInput.value.trim().toLowerCase();
        renderCards();
      }});

      document.addEventListener("keydown", (event) => {{
        if (event.key === "/" && document.activeElement !== searchInput && !event.ctrlKey && !event.metaKey) {{
          event.preventDefault();
          searchInput.focus();
        }} else if (event.key === "Escape" && document.activeElement === searchInput) {{
          searchInput.value = "";
          state.query = "";
          searchInput.blur();
          renderCards();
        }}
      }});

      loadSaved();
      initTheme();
      updateCounts();
      renderSources();
      renderCards();
    }})();
  </script>
</body>
</html>
"""


def generate_digest(config_path: Path, output_dir: Path) -> dict:
    """Fetch all configured feeds concurrently, build payload, and write output artifacts."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    feeds = list(config.get("feeds", []))
    tz_name = str(config.get("timezone", "Europe/Rome"))

    all_items: list[dict] = []
    source_results: list[dict] = []

    with ThreadPoolExecutor(max_workers=8) as executor:
        future_map = {executor.submit(fetch_feed, feed): feed for feed in feeds}
        for future in as_completed(future_map):
            feed_cfg, items, error = future.result()
            ok = error is None and len(items) > 0
            source_results.append(
                {
                    "name": feed_cfg["name"],
                    "category": feed_cfg["category"],
                    "lang": str(feed_cfg.get("lang", "EN")).upper(),
                    "ok": ok,
                    "count": len(items),
                    "error": error or ("nessun articolo" if len(items) == 0 else None),
                }
            )
            if items:
                all_items.extend(items)
                print(f"[OK]  {feed_cfg['name']} ({feed_cfg['lang']}) -> {len(items)} articoli")
            else:
                print(f"[ERR] {feed_cfg['name']} -> {error or 'nessun articolo'}", file=sys.stderr)

    # Keep source list in original config order.
    order = {f["name"]: idx for idx, f in enumerate(feeds)}
    source_results.sort(key=lambda s: order.get(s["name"], 999))

    deduped = dedupe_and_sort(all_items)
    if not deduped:
        raise RuntimeError("Nessun articolo recuperato da alcuna fonte RSS/Atom.")

    now_utc = datetime.now(timezone.utc)
    sources_ok = sum(1 for s in source_results if s["ok"])

    payload = {
        "title": config.get("title", "Daily Pulse — Tech, AI & Gaming"),
        "subtitle": config.get("subtitle", "Rassegna giornaliera automatica"),
        "repo_url": config.get("repo_url", "https://github.com/acejoker93/daily-tech-gaming-digest"),
        "timezone": tz_name,
        "generated_at": now_utc.isoformat(),
        "generated_label": format_italian_datetime(now_utc, tz_name),
        "categories": config.get("categories", {}),
        "stats": {
            "total_articles": len(deduped),
            "tech_articles": sum(1 for i in deduped if i["category"] == "tech"),
            "gaming_articles": sum(1 for i in deduped if i["category"] == "gaming"),
            "sources_ok": sources_ok,
            "sources_total": len(source_results),
        },
        "sources": source_results,
        "items": deduped,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "digest.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (output_dir / "index.html").write_text(render_html(payload), encoding="utf-8")
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    print(
        f"\nRassegna generata in '{output_dir}': "
        f"{payload['stats']['total_articles']} articoli "
        f"({payload['stats']['tech_articles']} Tech & AI, "
        f"{payload['stats']['gaming_articles']} Gaming) "
        f"da {sources_ok}/{len(source_results)} fonti."
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Genera una rassegna statica HTML/JSON da feed RSS/Atom."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/feeds.json"),
        help="Percorso al file JSON di configurazione dei feed.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("dist"),
        help="Cartella di output per index.html e digest.json.",
    )
    args = parser.parse_args(argv)
    generate_digest(args.config, args.output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
