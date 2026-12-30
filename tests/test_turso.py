"""Tests for the zero-dependency Turso Hrana v2 HTTP adapter."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import PKMDatabase
from turso import normalize_turso_url, split_sql_statements


def _decode_hrana_arg(arg: dict):
    t = arg.get("type")
    if t == "null":
        return None
    if t == "integer":
        if not isinstance(arg.get("value"), str):
            raise ValueError("Hrana integer value must be a string")
        return int(arg["value"])
    if t == "float":
        val = arg.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError("Hrana float value must be a JSON number")
        return float(val)
    if t == "blob":
        return base64.b64decode(arg["base64"])
    if t == "text":
        return str(arg.get("value", ""))
    raise ValueError(f"Unknown Hrana arg type: {t}")


def _encode_hrana_cell(val):
    if val is None:
        return {"type": "null"}
    if isinstance(val, int) and not isinstance(val, bool):
        return {"type": "integer", "value": str(val)}
    if isinstance(val, float):
        return {"type": "float", "value": val}
    if isinstance(val, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(val)).decode("ascii")}
    return {"type": "text", "value": str(val)}


class MockHranaServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, db_path: str, token: str = "test-token", disable_fts5: bool = False):
        self.db_path = db_path
        self.token = token
        self.disable_fts5 = disable_fts5
        self.streams: dict[str, sqlite3.Connection] = {}
        self.lock = threading.Lock()
        self.next_stream = 1
        super().__init__(addr, MockHranaHandler)


class MockHranaHandler(BaseHTTPRequestHandler):
    server: MockHranaServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def do_POST(self):
        if self.path != "/v2/pipeline":
            self.send_response(404)
            self.end_headers()
            return
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b"Unauthorized")
            return

        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        baton = payload.get("baton")

        with self.server.lock:
            if baton and baton in self.server.streams:
                conn = self.server.streams[baton]
            else:
                baton = f"baton-{self.server.next_stream}"
                self.server.next_stream += 1
                conn = sqlite3.connect(self.server.db_path, isolation_level=None, check_same_thread=False)
                self.server.streams[baton] = conn

        results = []
        closed = False
        for req in payload.get("requests", []):
            rtype = req.get("type")
            if rtype == "close":
                with self.server.lock:
                    c = self.server.streams.pop(baton, None)
                    if c is not None:
                        c.close()
                baton = None
                closed = True
                results.append({"type": "ok", "response": {"type": "close"}})
                continue
            if rtype == "execute":
                stmt = req["stmt"]
                sql = stmt["sql"]
                if self.server.disable_fts5 and "fts5" in sql.lower():
                    results.append({"type": "error", "error": {"message": "no such module: fts5"}})
                    continue
                try:
                    args = [_decode_hrana_arg(a) for a in stmt.get("args", [])]
                    cur = conn.execute(sql, args)
                    cols = [{"name": d[0], "decltype": None} for d in (cur.description or [])]
                    rows = [[_encode_hrana_cell(v) for v in row] for row in (cur.fetchall() if cur.description else [])]
                    results.append({
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": cols,
                                "rows": rows,
                                "affected_row_count": max(cur.rowcount, 0),
                                "last_insert_rowid": str(cur.lastrowid) if cur.lastrowid else None,
                            },
                        },
                    })
                except Exception as exc:
                    results.append({"type": "error", "error": {"message": str(exc)}})

        out = json.dumps({
            "baton": None if closed else baton,
            "base_url": None,
            "results": results,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class TestTursoAdapter(unittest.TestCase):
    def test_url_normalization_and_sql_splitter(self):
        self.assertEqual(
            normalize_turso_url("libsql://my-db-org.turso.io/"),
            "https://my-db-org.turso.io",
        )
        self.assertEqual(
            normalize_turso_url("https://my-db-org.turso.io/v2/pipeline"),
            "https://my-db-org.turso.io",
        )
        stmts = split_sql_statements("CREATE TABLE t (a TEXT); -- comment; ignored\nINSERT INTO t VALUES ('a;b');")
        self.assertEqual(len(stmts), 2)
        self.assertIn("'a;b'", stmts[1])

    def _run_with_mock(self, disable_fts5: bool = False):
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        srv = MockHranaServer(("127.0.0.1", 0), tmp.name, disable_fts5=disable_fts5)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        old_url = os.environ.get("TURSO_DATABASE_URL")
        old_tok = os.environ.get("TURSO_AUTH_TOKEN")
        os.environ["TURSO_DATABASE_URL"] = f"http://127.0.0.1:{port}"
        os.environ["TURSO_AUTH_TOKEN"] = "test-token"
        try:
            db = PKMDatabase(use_turso=True)
            info = db.get_db_info()
            self.assertEqual(info["backend"], "turso")
            self.assertEqual(info["fts_enabled"], not disable_fts5)

            # Create, update, search, delete a note
            created = db.create_note({
                "title": "Turso Note",
                "content": "Persisted over HTTP with #turso.\n- [ ] Verify sync\n",
                "tags": ["cloud"],
            })
            self.assertEqual(created["title"], "Turso Note")
            self.assertIsNotNone(created["id"])

            updated = db.update_note(created["id"], {
                "title": "Turso Note Updated",
                "content": "Updated content mentioning Turso cloud.\n- [x] Verify sync\n",
            })
            self.assertEqual(updated["title"], "Turso Note Updated")

            found = db.list_notes(q="Turso")
            self.assertEqual(found["total"], 1)
            self.assertEqual(found["items"][0]["id"], created["id"])

            # Verify migration from bundled pkm.db if it exists
            bundled = Path(__file__).resolve().parent.parent / "pkm.db"
            if bundled.is_file():
                counts = db.migrate_from_sqlite(str(bundled))
                self.assertGreater(counts.get("notes", 0), 0)

            # Delete created note
            self.assertTrue(db.delete_note(created["id"], permanent=True))
            self.assertIsNone(db.get_note(created["id"]))
        finally:
            if old_url is None:
                os.environ.pop("TURSO_DATABASE_URL", None)
            else:
                os.environ["TURSO_DATABASE_URL"] = old_url
            if old_tok is None:
                os.environ.pop("TURSO_AUTH_TOKEN", None)
            else:
                os.environ["TURSO_AUTH_TOKEN"] = old_tok
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=3)
            try:
                os.unlink(tmp.name)
            except OSError:
                pass

    def test_turso_crud_and_migration_with_fts5(self):
        self._run_with_mock(disable_fts5=False)

    def test_turso_crud_and_search_fallback_without_fts5(self):
        self._run_with_mock(disable_fts5=True)


if __name__ == "__main__":
    unittest.main()
