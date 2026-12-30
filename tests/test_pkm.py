"""Automated tests for Synapse PKM SQLite database layer and HTTP API."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import PKMHTTPServer
from db import PKMDatabase, extract_inline_tags, extract_markdown_tasks, extract_wikilinks


class TestPKMParsers(unittest.TestCase):
    def test_extract_wikilinks_skips_code(self) -> None:
        md = (
            "Check [[Zettelkasten Method]] and [[Spaced Repetition|SRS]].\n"
            "Inline `[[Ignored Link]]` should not match.\n"
            "```\n[[Code Block Link]]\n```\n"
        )
        links = extract_wikilinks(md)
        targets = [(l["target"], l["alias"]) for l in links]
        self.assertEqual(targets, [("Zettelkasten Method", ""), ("Spaced Repetition", "SRS")])

    def test_extract_inline_tags(self) -> None:
        md = "# Heading #NotATag\nBody with #pkm and #deep-work plus https://example.com/#frag and `#code`\n"
        tags = extract_inline_tags(md)
        self.assertIn("pkm", tags)
        self.assertIn("deep-work", tags)
        self.assertNotIn("frag", tags)
        self.assertNotIn("code", tags)

    def test_extract_markdown_tasks(self) -> None:
        md = "- [ ] Buy milk !high @2026-12-25\n- [x] Done item\n```\n- [ ] Not a task\n```\n"
        tasks = extract_markdown_tasks(md)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["status"], "todo")
        self.assertEqual(tasks[0]["priority"], "high")
        self.assertEqual(tasks[0]["due_date"], "2026-12-25")
        self.assertEqual(tasks[1]["status"], "done")


class TestPKMDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = PKMDatabase(self.tmp.name)

    def tearDown(self) -> None:
        del self.db
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def test_notes_links_backlinks_and_fts(self) -> None:
        a = self.db.create_note({
            "title": "Alpha Concept",
            "content": "Links to [[Beta Concept]] and mentions #knowledge.\n- [ ] Verify link\n",
            "tags": ["core"],
        })
        b = self.db.create_note({
            "title": "Beta Concept",
            "content": "This explains Beta Concept cleanly and references Alpha Concept without brackets.",
        })

        # Incoming link from A should automatically resolve to B once B is created
        b_full = self.db.get_note(b["id"])
        self.assertIsNotNone(b_full)
        self.assertEqual(len(b_full["connections"]["backlinks"]), 1)
        self.assertEqual(b_full["connections"]["backlinks"][0]["source_note_id"], a["id"])

        # FTS5 search finds by content & tag
        res = self.db.list_notes(q="knowledge")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], a["id"])

        # Link unlinked mention
        updated_b = self.db.link_unlinked_mention(b["id"], a["id"])
        self.assertIn("[[Alpha Concept]]", updated_b["content"])

        # Synced markdown task toggles back into note
        tasks = self.db.list_tasks(source="note")
        self.assertEqual(len(tasks), 1)
        self.db.update_task(tasks[0]["id"], {"status": "done"})
        a_after = self.db.get_note(a["id"])
        self.assertIn("- [x] Verify link", a_after["content"])

    def test_versions_and_restore(self) -> None:
        n = self.db.create_note({"title": "History Note", "content": "Version one content."})
        snap = self.db.create_manual_snapshot(n["id"])
        self.db.update_note(n["id"], {"content": "Version two modified content."})
        restored = self.db.restore_version(n["id"], snap["id"])
        self.assertEqual(restored["content"], "Version one content.")
        self.assertGreaterEqual(len(self.db.list_versions(n["id"])), 2)

    def test_flashcards_sm2_progression(self) -> None:
        fc = self.db.create_flashcard({"front": "Q?", "back": "A!", "deck": "Test"})
        r1 = self.db.review_flashcard(fc["id"], 3)  # Good -> 1 day
        self.assertEqual(r1["interval_days"], 1)
        r2 = self.db.review_flashcard(fc["id"], 3)  # Good -> 6 days
        self.assertEqual(r2["interval_days"], 6)
        r3 = self.db.review_flashcard(fc["id"], 1)  # Again -> reset to 1 day
        self.assertEqual(r3["interval_days"], 1)
        self.assertEqual(r3["lapses"], 1)

    def test_seed_graph_export_import(self) -> None:
        res = self.db.seed_sample_data()
        self.assertTrue(res["seeded"])
        graph = self.db.get_graph_data(include_orphans=True, include_unresolved=True)
        self.assertGreaterEqual(len(graph["nodes"]), 10)
        self.assertGreaterEqual(len(graph["edges"]), 10)

        # Markdown ZIP export
        zip_bytes = self.db.export_markdown_zip()
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            md_files = [n for n in zf.namelist() if n.endswith(".md")]
            self.assertGreaterEqual(len(md_files), 10)

        # Bookmark -> Literature Note conversion
        bm = self.db.create_bookmark({"title": "Great Essay", "url": "https://example.com/essay", "excerpt": "Wisdom"})
        lit = self.db.convert_bookmark_to_note(bm["id"])
        self.assertEqual(lit["note_type"], "literature")
        self.assertIn("Wisdom", lit["content"])


class TestPKMHTTPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = PKMDatabase(self.tmp.name)
        self.db.seed_sample_data()
        self.server = PKMHTTPServer(("127.0.0.1", 0), self.db)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        try:
            os.unlink(self.tmp.name)
        except OSError:
            pass

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_api_smoke(self) -> None:
        status, health = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, dash = self._req("GET", "/api/dashboard")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(dash["stats"]["total_notes"], 10)

        status, created = self._req("POST", "/api/notes", {"title": "HTTP Test Note", "content": "Hello FTS5 world"})
        self.assertEqual(status, 201)
        nid = created["id"]

        status, search = self._req("GET", "/api/search?q=FTS5")
        self.assertEqual(status, 200)
        self.assertTrue(any(n["id"] == nid for n in search["notes"]))

        status, daily = self._req("POST", "/api/daily", {"date": "2026-12-21"})
        self.assertEqual(status, 200)
        self.assertEqual(daily["note_type"], "journal")

        # Soft delete + permanent delete
        self._req("DELETE", f"/api/notes/{nid}")
        self._req("DELETE", f"/api/notes/{nid}?permanent=true")

        # Static index served
        with urllib.request.urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Synapse PKM", html)


if __name__ == "__main__":
    unittest.main()
