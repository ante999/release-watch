#!/usr/bin/env python3
"""無期限アーカイブのマージ・前回分保持の単体テスト。

実行: .venv/bin/python -m unittest discover -s tests -v
"""

import importlib.util
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("collector", ROOT / "collector.py")
collector = importlib.util.module_from_spec(spec)
sys.modules["collector"] = collector
spec.loader.exec_module(collector)


def item(link, published="2026-12-01T00:00:00Z", source_id="openai", title="t"):
    return {
        "title": title,
        "link": link,
        "published": published,
        "excerpt": "",
        "source_id": source_id,
        "source_name": source_id,
        "category": "lab",
        "security": False,
    }


class MergeArchiveItemsTest(unittest.TestCase):
    def test_old_items_are_kept_forever(self):
        previous = [item("https://example.com/old", "2024-04-09T00:00:00Z")]
        current = [item("https://example.com/new", "2026-12-25T00:00:00Z")]
        merged, added = collector.merge_archive_items(
            previous, current, "2026-12-25T01:00:00Z", "2026-12-25T00:00:00Z"
        )
        self.assertEqual(added, 1)
        self.assertEqual(
            [i["link"] for i in merged],
            ["https://example.com/new", "https://example.com/old"],
        )
        old = merged[1]
        # アーカイブ開始前からあった記事の first_seen_at は不明のまま。
        self.assertIsNone(old["first_seen_at"])
        self.assertEqual(old["last_seen_at"], "2026-12-25T00:00:00Z")
        self.assertEqual(merged[0]["first_seen_at"], "2026-12-25T01:00:00Z")

    def test_existing_item_updates_but_keeps_first_seen(self):
        previous = [
            {
                **item("https://example.com/a", title="old title"),
                "first_seen_at": "2026-12-18T00:00:00Z",
                "last_seen_at": "2026-12-20T00:00:00Z",
            }
        ]
        current = [item("https://example.com/a", title="new title")]
        merged, added = collector.merge_archive_items(
            previous, current, "2026-12-25T01:00:00Z"
        )
        self.assertEqual(added, 0)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["title"], "new title")
        self.assertEqual(merged[0]["first_seen_at"], "2026-12-18T00:00:00Z")
        self.assertEqual(merged[0]["last_seen_at"], "2026-12-25T01:00:00Z")

    def test_duplicate_links_in_previous_are_deduped(self):
        previous = [item("https://example.com/a"), item("https://example.com/a")]
        merged, added = collector.merge_archive_items(previous, [], "2026-12-25T01:00:00Z")
        self.assertEqual((len(merged), added), (1, 0))


class CarryOverFailedSourcesTest(unittest.TestCase):
    def test_failed_source_is_filled_from_previous_up_to_cap(self):
        sources = [
            {"id": "openai", "status": "error", "item_count": 0, "error": "HTTP 500"},
            {"id": "google-ai", "status": "ok", "item_count": 1, "error": None},
        ]
        previous = [
            {**item(f"https://example.com/{n}", f"2026-12-{20 - n:02d}T00:00:00Z"),
             "first_seen_at": None, "last_seen_at": "2026-12-24T00:00:00Z"}
            for n in range(5)
        ]
        feed_defs = [{"id": "openai", "cap": 3}, {"id": "google-ai", "cap": 30}]
        carried = collector.carry_over_failed_sources(
            sources, [item("https://example.com/current", source_id="google-ai")],
            previous, feed_defs,
        )
        self.assertEqual(len(carried), 3)
        # アーカイブ専用フィールドは表示用へ持ち込まない。
        self.assertNotIn("first_seen_at", carried[0])
        self.assertEqual(sources[0]["item_count"], 3)
        self.assertEqual(sources[0]["fetched_item_count"], 0)
        self.assertTrue(sources[0]["carried_over"])
        self.assertIn("前回取得分を表示中", sources[0]["error"])
        self.assertFalse(sources[1]["carried_over"])


class FetchPreviousJsonTest(unittest.TestCase):
    def test_404_returns_none_for_first_run(self):
        error = urllib.error.HTTPError("url", 404, "not found", None, None)
        with mock.patch.object(collector, "fetch_feed", side_effect=error):
            self.assertIsNone(
                collector.fetch_previous_json("https://example.com/", "feed-archive.json")
            )

    def test_500_aborts_instead_of_truncating_archive(self):
        error = urllib.error.HTTPError("url", 500, "server error", None, None)
        with mock.patch.object(collector, "fetch_feed", side_effect=error):
            with self.assertRaises(collector.PreviousDataError):
                collector.fetch_previous_json("https://example.com/", "feed-archive.json")

    def test_broken_json_aborts(self):
        with mock.patch.object(collector, "fetch_feed", return_value=b"not json"):
            with self.assertRaises(collector.PreviousDataError):
                collector.fetch_previous_json("https://example.com/", "feed-archive.json")


class CollectConfigArchiveTest(unittest.TestCase):
    def run_collect(self, previous_archive, previous_current, collect_results):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        feeds_path = root / "feeds.json"
        feeds_path.write_text(json.dumps({
            "categories": [{"id": "lab", "label": "AIラボ"}],
            "feeds": [
                {"id": "openai", "name": "OpenAI", "category": "lab",
                 "feed_url": "https://example.com/feed", "site_url": "https://example.com/",
                 "cap": 30, "enabled": True},
            ],
        }), encoding="utf-8")
        out_path = root / "public" / "ai-feed.json"

        def fake_previous(base_url, filename):
            return previous_archive if "archive" in filename else previous_current

        with mock.patch.object(collector, "fetch_previous_json", side_effect=fake_previous), \
                mock.patch.object(collector, "collect_one", side_effect=collect_results), \
                mock.patch.object(collector, "FETCH_INTERVAL_SEC", 0):
            result = collector.collect_config(feeds_path, out_path, "https://example.com/")
        return result, out_path

    def ok_status(self, count):
        return {"id": "openai", "name": "OpenAI", "category": "lab",
                "feed_url": "https://example.com/feed", "site_url": "https://example.com/",
                "status": "ok", "last_fetched": "2026-12-25T01:00:00Z",
                "item_count": count, "error": None}

    def test_first_run_seeds_archive_from_previous_current(self):
        previous_current = {
            "generated_at": "2026-12-25T00:00:00Z",
            "items": [item("https://example.com/old", "2026-12-01T00:00:00Z")],
        }
        result, out_path = self.run_collect(
            None, previous_current,
            [(self.ok_status(1), [item("https://example.com/new", "2026-12-25T00:00:00Z")])],
        )
        self.assertEqual(result, 0)
        archive = json.loads((out_path.parent / "ai-feed-archive.json").read_text())
        self.assertEqual(archive["archive"]["retention"], "unlimited")
        self.assertEqual(archive["archive"]["item_count"], 2)
        self.assertEqual(archive["archive"]["added_item_count"], 1)
        self.assertEqual(archive["archive"]["oldest_published"], "2026-12-01T00:00:00Z")
        current = json.loads(out_path.read_text())
        self.assertEqual(len(current["items"]), 1)

    def test_failed_source_keeps_previous_items_in_current_and_archive(self):
        previous_archive = {
            "generated_at": "2026-12-25T00:00:00Z",
            "items": [item("https://example.com/old", "2026-12-01T00:00:00Z")],
        }
        error_status = {**self.ok_status(0), "status": "error", "error": "HTTP 500"}
        result, out_path = self.run_collect(
            previous_archive, None, [(error_status, [])]
        )
        self.assertEqual(result, 0)
        current = json.loads(out_path.read_text())
        self.assertEqual([i["link"] for i in current["items"]], ["https://example.com/old"])
        self.assertTrue(current["sources"][0]["carried_over"])
        archive = json.loads((out_path.parent / "ai-feed-archive.json").read_text())
        self.assertEqual(archive["archive"]["item_count"], 1)
        self.assertEqual(archive["archive"]["added_item_count"], 0)


if __name__ == "__main__":
    unittest.main()


class ElicitBlogParserTest(unittest.TestCase):
    def test_extracts_cards_and_dedupes(self):
        body = (
            '<time datetime="2026-12-23T00:00:00.000Z">Dec 23, 2026</time>'
            '<a href="./blog/elicit-sage-partnership"><h2>Elicit and Sage partner</h2>'
            "<p>Full text of journals</p></a>"
            '<time datetime="2026-12-23T00:00:00.000Z">Dec 23, 2026</time>'
            '<a href="./blog/elicit-sage-partnership"><h2>Elicit and Sage partner</h2></a>'
            '<time datetime="2026-12-21T00:00:00.000Z">Dec 21, 2026</time>'
            '<a href="./blog/scaling-grantmaking"><h3>Scaling Grantmaking</h3>'
            "<p>Can AI help?</p></a>"
        ).encode()
        feed_def = {"id": "elicit", "name": "Elicit", "category": "research"}
        items = collector.parse_elicit_blog(feed_def, body)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["link"], "https://elicit.com/blog/elicit-sage-partnership")
        self.assertEqual(items[0]["published"], "2026-12-23T00:00:00Z")
        self.assertEqual(items[0]["excerpt"], "Full text of journals")
        self.assertEqual(items[1]["title"], "Scaling Grantmaking")

    def test_empty_page_returns_no_items(self):
        feed_def = {"id": "elicit", "name": "Elicit", "category": "research"}
        self.assertEqual(collector.parse_elicit_blog(feed_def, b"<html></html>"), [])


class ConsensusBlogParserTest(unittest.TestCase):
    def test_extracts_lead_and_row_cards(self):
        body = (
            '<a href="./our-partnership-with-bmj-group/">'
            "<p>Company news · Dec 9, 2026</p>"
            "<h2>Announcing Our Partnership with BMJ Group</h2></a>"
            '<a href="./introducing-skills/">'
            "<p>Company news</p><h3>Introducing Skills: Research on Repeat</h3>"
            "<p>Skills are ready-to-run workflows.</p><p>Oct 5, 2026</p></a>"
            '<a href="./introducing-skills/">'
            "<h3>Introducing Skills: Research on Repeat</h3><p>Oct 5, 2026</p></a>"
        ).encode()
        feed_def = {"id": "consensus", "name": "Consensus", "category": "research"}
        items = collector.parse_consensus_blog(feed_def, body)
        self.assertEqual(len(items), 2)
        self.assertEqual(
            items[0]["link"],
            "https://consensus.app/home/blog/our-partnership-with-bmj-group/",
        )
        self.assertEqual(items[0]["published"], "2026-12-09T00:00:00Z")
        self.assertEqual(items[1]["published"], "2026-10-05T00:00:00Z")
        self.assertEqual(items[1]["excerpt"], "Skills are ready-to-run workflows.")


class OpenEvidenceNewsParserTest(unittest.TestCase):
    def test_extracts_articles_from_rsc_payload(self):
        import json as _json

        payload = (
            'a:["$","$L29",null,{"articles":['
            '{"slug":"sage-partnership","title":"Sage and OpenEvidence Partner",'
            '"description":"Peer-reviewed research at the point of care.",'
            '"visible":true,"dt_posted":"2026-12-10T00:00:00Z"},'
            '{"slug":"hidden","title":"Hidden","visible":false,'
            '"dt_posted":"2026-12-01T00:00:00Z"}'
            "]}]"
        )
        body = (
            "<script>self.__next_f.push([1,"
            + _json.dumps(payload)
            + "])</script>"
        ).encode()
        feed_def = {"id": "openevidence", "name": "OpenEvidence", "category": "research"}
        items = collector.parse_openevidence_news(feed_def, body)
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["link"],
            "https://www.openevidence.com/announcements/sage-partnership",
        )
        self.assertEqual(items[0]["published"], "2026-12-10T00:00:00Z")

    def test_missing_payload_returns_no_items(self):
        feed_def = {"id": "openevidence", "name": "OpenEvidence", "category": "research"}
        self.assertEqual(collector.parse_openevidence_news(feed_def, b"<html></html>"), [])
