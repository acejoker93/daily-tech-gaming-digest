"""Unit tests for scripts/generate_digest.py."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import generate_digest as gd  # noqa: E402


RSS_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Tech Feed</title>
    <item>
      <title>Nuovo chip &amp; AI locale</title>
      <link>https://example.com/articolo-1?utm_source=rss</link>
      <description><![CDATA[<p>Un riassunto <strong>interessante</strong> &amp; veloce.</p>]]></description>
      <pubDate>Mon, 28 Dec 2026 08:30:00 GMT</pubDate>
    </item>
    <item>
      <title>Link pericoloso ignorato</title>
      <link>javascript:alert(1)</link>
      <description>Non deve entrare.</description>
    </item>
  </channel>
</rss>
"""

ATOM_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Test Gaming Feed</title>
  <entry>
    <title>Recensione del gioco dell'anno</title>
    <link rel="self" href="https://example.com/feed/entry-1"/>
    <link rel="alternate" href="https://example.com/giochi/recensione-1"/>
    <summary type="html">&lt;div&gt;Un titolo straordinario con &amp;amp; grafica curata.&lt;/div&gt;</summary>
    <published>2026-12-28T07:15:00Z</published>
  </entry>
</feed>
"""


class TestGenerateDigest(unittest.TestCase):
    def test_sanitize_url(self) -> None:
        self.assertEqual(gd.sanitize_url("https://example.com/news"), "https://example.com/news")
        self.assertEqual(gd.sanitize_url("http://example.com/a?b=1"), "http://example.com/a?b=1")
        self.assertIsNone(gd.sanitize_url("javascript:alert(1)"))
        self.assertIsNone(gd.sanitize_url("data:text/html,<script>alert(1)</script>"))
        self.assertIsNone(gd.sanitize_url(""))
        self.assertIsNone(gd.sanitize_url(None))
        self.assertIsNone(gd.sanitize_url("not-a-url"))

    def test_clean_text_strips_html_decodes_and_truncates(self) -> None:
        raw = "<p>Ciao &amp; benvenuti nel <b>futuro</b> della tecnologia moderna</p>"
        self.assertEqual(
            gd.clean_text(raw, max_len=190),
            "Ciao & benvenuti nel futuro della tecnologia moderna",
        )
        truncated = gd.clean_text(
            "Una frase molto lunga pensata per verificare il troncamento pulito su confine di parola.",
            max_len=45,
        )
        self.assertTrue(truncated.endswith("…"))
        self.assertLessEqual(len(truncated), 45)
        self.assertFalse(truncated.endswith(" …"))

    def test_parse_rss_xml(self) -> None:
        cfg = {"name": "Test Tech", "category": "tech", "lang": "IT", "max_items": 5}
        items = gd.parse_feed_xml(RSS_SAMPLE, cfg)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["title"], "Nuovo chip & AI locale")
        self.assertEqual(item["source"], "Test Tech")
        self.assertEqual(item["category"], "tech")
        self.assertEqual(item["lang"], "IT")
        self.assertEqual(item["summary"], "Un riassunto interessante & veloce.")
        self.assertEqual(
            item["published_ts"],
            int(datetime(2026, 12, 28, 8, 30, tzinfo=timezone.utc).timestamp()),
        )

    def test_parse_atom_xml(self) -> None:
        cfg = {"name": "Test Gaming", "category": "gaming", "lang": "IT", "max_items": 5}
        items = gd.parse_feed_xml(ATOM_SAMPLE, cfg)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["url"], "https://example.com/giochi/recensione-1")
        self.assertEqual(item["summary"], "Un titolo straordinario con & grafica curata.")
        self.assertEqual(
            item["published_ts"],
            int(datetime(2026, 12, 28, 7, 15, tzinfo=timezone.utc).timestamp()),
        )

    def test_dedupe_and_sort(self) -> None:
        items = [
            {
                "id": "1",
                "title": "Articolo Vecchio",
                "url": "https://example.com/old",
                "summary": "s",
                "published_ts": 1000,
            },
            {
                "id": "2",
                "title": "Notizia Duplicata",
                "url": "https://example.com/story?utm_source=twitter",
                "summary": "breve",
                "published_ts": 2000,
            },
            {
                "id": "3",
                "title": "Notizia Duplicata",
                "url": "https://www.example.com/story/",
                "summary": "riassunto piu dettagliato",
                "published_ts": 2500,
            },
            {
                "id": "4",
                "title": "Senza Data",
                "url": "https://example.com/nodate",
                "summary": "",
                "published_ts": None,
            },
        ]
        result = gd.dedupe_and_sort(items)
        self.assertEqual([r["id"] for r in result], ["3", "1", "4"])

    def test_render_html_escapes_script_tag(self) -> None:
        payload = {
            "title": "Daily Pulse — Tech, AI & Gaming",
            "subtitle": "Test",
            "repo_url": "https://github.com/acejoker93/daily-tech-gaming-digest",
            "generated_label": "Lunedì 28 dicembre 2026, 09:00",
            "categories": {"tech": {"label": "Tech & AI"}, "gaming": {"label": "Gaming"}},
            "stats": {"total_articles": 1, "sources_ok": 1, "sources_total": 1},
            "sources": [{"name": "Fonte", "lang": "IT", "ok": True, "count": 1}],
            "items": [
                {
                    "id": "abc",
                    "title": "Test </script><script>alert(1)</script>",
                    "url": "https://example.com/safe",
                    "summary": "Riassunto </script>",
                    "source": "Fonte",
                    "category": "tech",
                    "lang": "IT",
                    "published_iso": "2026-12-28T08:00:00+00:00",
                    "published_ts": 1798444800,
                }
            ],
        }
        rendered = gd.render_html(payload)
        self.assertIn("<!DOCTYPE html>", rendered)
        self.assertIn('<script id="digest-data" type="application/json">', rendered)
        self.assertNotIn("Test </script>", rendered)
        self.assertIn("Test <\\/script>", rendered)


if __name__ == "__main__":
    unittest.main()
