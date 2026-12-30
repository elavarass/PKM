"""Personal Knowledge Management (PKM) Web Application Server.

Zero-dependency multi-threaded HTTP server powered by Python stdlib and SQLite.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import mimetypes
import re
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from db import DEFAULT_DB_PATH, PKMDatabase, resolve_db_path

STATIC_DIR = Path(__file__).resolve().parent / "public"

_SERVERLESS_DB: Optional[PKMDatabase] = None
_SERVERLESS_DB_LOCK = threading.Lock()


def get_serverless_db() -> PKMDatabase:
    """Lazily initialize a singleton PKMDatabase for serverless runtimes (e.g. Vercel)."""
    global _SERVERLESS_DB
    if _SERVERLESS_DB is not None:
        return _SERVERLESS_DB
    with _SERVERLESS_DB_LOCK:
        if _SERVERLESS_DB is None:
            db = PKMDatabase()
            info = db.get_db_info()
            if info.get("tables", {}).get("notes", 0) == 0:
                if db.is_turso and Path(DEFAULT_DB_PATH).is_file():
                    db.migrate_from_sqlite(DEFAULT_DB_PATH)
                else:
                    db.seed_sample_data()
            _SERVERLESS_DB = db
    return _SERVERLESS_DB

MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".md": "text/markdown; charset=utf-8",
}


class PKMHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], db: PKMDatabase) -> None:
        self.db = db
        super().__init__(server_address, PKMRequestHandler)


class PKMRequestHandler(BaseHTTPRequestHandler):
    server: PKMHTTPServer

    def _get_db(self) -> PKMDatabase:
        srv = getattr(self, "server", None)
        db = getattr(srv, "db", None)
        if db is not None:
            return db
        return get_serverless_db()

    def log_message(self, format: str, *args: Any) -> None:
        # Clean concise request logs (skip noisy polling if needed)
        return

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    def _send_bytes(
        self,
        data: bytes,
        status: int = 200,
        content_type: str = "application/octet-stream",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            raw,
            status=status,
            content_type="application/json; charset=utf-8",
            extra_headers={"Cache-Control": "no-store"},
        )

    def _send_error_json(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _read_json(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len else 0
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length <= 0:
            return {}
        if length > 20 * 1024 * 1024:
            raise ValueError("Payload too large (max 20 MB)")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object")
        return parsed

    def _parse_bool(self, qs: Dict[str, list[str]], key: str) -> Optional[bool]:
        val = qs.get(key, [None])[0]
        if val is None or val == "":
            return None
        return val.lower() in ("1", "true", "yes")

    # ------------------------------------------------------------------
    # HTTP verb dispatch
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/"):
            try:
                self._route_api(method, path, qs)
            except ValueError as exc:
                self._send_error_json(str(exc), 400)
            except json.JSONDecodeError:
                self._send_error_json("Invalid JSON body", 400)
            except Exception as exc:
                self._send_error_json(f"Internal server error: {exc}", 500)
            return

        if method != "GET":
            self._send_error_json("Method not allowed", 405)
            return
        self._serve_static(path)

    # ------------------------------------------------------------------
    # Static file serving
    # ------------------------------------------------------------------

    def _serve_static(self, path: str) -> None:
        if path in ("/", ""):
            target = STATIC_DIR / "index.html"
        else:
            rel = path.lstrip("/")
            candidate = (STATIC_DIR / rel).resolve()
            if not str(candidate).startswith(str(STATIC_DIR.resolve())) or not candidate.is_file():
                # SPA fallback for clean browser navigation
                if "." not in Path(rel).name:
                    target = STATIC_DIR / "index.html"
                else:
                    self._send_bytes(b"Not found", 404, "text/plain; charset=utf-8")
                    return
            else:
                target = candidate

        if not target.is_file():
            self._send_bytes(b"index.html missing", 404, "text/plain; charset=utf-8")
            return

        ext = target.suffix.lower()
        ctype = MIME_OVERRIDES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        headers = {"Cache-Control": "no-cache"} if ext in (".html", ".js", ".css") else {"Cache-Control": "public, max-age=3600"}
        self._send_bytes(target.read_bytes(), 200, ctype, headers)

    # ------------------------------------------------------------------
    # REST API Router
    # ------------------------------------------------------------------

    def _route_api(self, method: str, path: str, qs: Dict[str, list[str]]) -> None:
        db = self._get_db()

        def first(key: str, default: str = "") -> str:
            vals = qs.get(key)
            return vals[0] if vals else default

        # Health & Dashboard
        if path == "/api/health" and method == "GET":
            self._send_json({"status": "ok", "time": dt.datetime.now(dt.timezone.utc).isoformat()})
            return

        if path == "/api/dashboard" and method == "GET":
            self._send_json(db.get_dashboard())
            return

        if path == "/api/search" and method == "GET":
            self._send_json(db.search_global(first("q"), limit=int(first("limit", "25"))))
            return

        # Graph
        if path == "/api/graph" and method == "GET":
            center_raw = first("center_id")
            folder_raw = first("folder_id")
            self._send_json(
                db.get_graph_data(
                    center_id=int(center_raw) if center_raw.isdigit() else None,
                    depth=int(first("depth", "1") or 1),
                    folder_id=int(folder_raw) if folder_raw.isdigit() else None,
                    tag=first("tag"),
                    include_orphans=self._parse_bool(qs, "orphans") is not False,
                    include_unresolved=self._parse_bool(qs, "unresolved") is True,
                )
            )
            return

        # Notes collection
        if path == "/api/notes":
            if method == "GET":
                res = db.list_notes(
                    q=first("q"),
                    folder_id=first("folder_id") or None,
                    tag=first("tag"),
                    note_type=first("note_type"),
                    status=first("status"),
                    favorite=self._parse_bool(qs, "favorite"),
                    pinned=self._parse_bool(qs, "pinned"),
                    archived=self._parse_bool(qs, "archived") is True,
                    trashed=self._parse_bool(qs, "trashed") is True,
                    sort_by=first("sort_by", "updated_at"),
                    sort_dir=first("sort_dir", "desc"),
                    limit=int(first("limit", "200") or 200),
                    offset=int(first("offset", "0") or 0),
                )
                self._send_json(res)
                return
            if method == "POST":
                body = self._read_json()
                note = db.create_note(body)
                self._send_json(note, 201)
                return

        if path == "/api/notes/by-title" and method == "GET":
            title = first("title").strip()
            if not title:
                raise ValueError("title query parameter required")
            note = db.get_note_by_title(title)
            if not note:
                self._send_error_json("Note not found", 404)
                return
            self._send_json(note)
            return

        if path == "/api/notes/empty-trash" and method == "POST":
            removed = db.empty_trash()
            self._send_json({"removed": removed})
            return

        # Single Note actions
        m = re.match(r"^/api/notes/(\d+)(/.*)?$", path)
        if m:
            nid = int(m.group(1))
            sub = m.group(2) or ""
            if sub == "":
                if method == "GET":
                    note = db.get_note(nid)
                    self._send_json(note) if note else self._send_error_json("Note not found", 404)
                    return
                if method in ("PUT", "PATCH"):
                    body = self._read_json()
                    note = db.update_note(nid, body)
                    self._send_json(note) if note else self._send_error_json("Note not found", 404)
                    return
                if method == "DELETE":
                    permanent = self._parse_bool(qs, "permanent") is True
                    ok = db.delete_note(nid, permanent=permanent)
                    self._send_json({"deleted": True}) if ok else self._send_error_json("Note not found", 404)
                    return

            if sub == "/toggle-task" and method == "POST":
                body = self._read_json()
                note = db.toggle_task_in_note(nid, int(body["line_index"]), bool(body["done"]))
                self._send_json(note) if note else self._send_error_json("Note not found", 404)
                return

            if sub == "/link-mention" and method == "POST":
                body = self._read_json()
                src_id = int(body["source_note_id"])
                note = db.link_unlinked_mention(src_id, nid)
                self._send_json(note) if note else self._send_error_json("Note not found", 404)
                return

            if sub == "/versions":
                if method == "GET":
                    self._send_json({"items": db.list_versions(nid)})
                    return
                if method == "POST":
                    snap = db.create_manual_snapshot(nid)
                    self._send_json(snap, 201) if snap else self._send_error_json("Note not found", 404)
                    return

            vm = re.match(r"^/versions/(\d+)$", sub)
            if vm and method == "GET":
                ver = db.get_version(int(vm.group(1)))
                self._send_json(ver) if ver else self._send_error_json("Version not found", 404)
                return

            rm = re.match(r"^/versions/(\d+)/restore$", sub)
            if rm and method == "POST":
                note = db.restore_version(nid, int(rm.group(1)))
                self._send_json(note) if note else self._send_error_json("Version or note not found", 404)
                return

            if sub == "/export.md" and method == "GET":
                note = db.get_note(nid)
                if not note:
                    self._send_error_json("Note not found", 404)
                    return
                safe = re.sub(r'[^A-Za-z0-9._ -]+', "_", note["title"]).strip() or f"note-{nid}"
                fm = [
                    "---",
                    f'title: "{note["title"].replace(chr(34), chr(39))}"',
                    f"type: {note['note_type']}",
                    f"status: {note['status']}",
                    f"tags: [{', '.join(note['tags'])}]",
                    f"updated: {note['updated_at']}",
                    "---",
                    "",
                ]
                raw = ("\n".join(fm) + note["content"]).encode("utf-8")
                self._send_bytes(
                    raw, 200, "text/markdown; charset=utf-8",
                    {"Content-Disposition": f'attachment; filename="{safe}.md"'},
                )
                return

        # Daily Notes & Calendar
        if path == "/api/daily" and method in ("GET", "POST"):
            date_str = first("date") or None
            if method == "POST":
                body = self._read_json()
                date_str = body.get("date") or date_str
            note = db.get_or_create_daily_note(date_str)
            self._send_json(note)
            return

        if path == "/api/calendar" and method == "GET":
            today = dt.date.today()
            year = int(first("year", str(today.year)))
            month = int(first("month", str(today.month)))
            month = max(1, min(12, month))
            self._send_json(db.get_calendar_month(year, month))
            return

        # Folders
        if path == "/api/folders":
            if method == "GET":
                self._send_json({"items": db.list_folders()})
                return
            if method == "POST":
                body = self._read_json()
                folder = db.create_folder(
                    body.get("name", ""),
                    body.get("parent_id"),
                    body.get("color", "#6366f1"),
                    body.get("icon", "folder"),
                )
                self._send_json(folder, 201)
                return

        m = re.match(r"^/api/folders/(\d+)$", path)
        if m:
            fid = int(m.group(1))
            if method in ("PUT", "PATCH"):
                folder = db.update_folder(fid, self._read_json())
                self._send_json(folder) if folder else self._send_error_json("Folder not found", 404)
                return
            if method == "DELETE":
                ok = db.delete_folder(fid)
                self._send_json({"deleted": True}) if ok else self._send_error_json("Folder not found", 404)
                return

        # Tags
        if path == "/api/tags" and method == "GET":
            self._send_json({"items": db.list_tags()})
            return

        m = re.match(r"^/api/tags/(\d+)$", path)
        if m and method in ("PUT", "PATCH"):
            tag = db.update_tag(int(m.group(1)), self._read_json())
            self._send_json(tag) if tag else self._send_error_json("Tag not found", 404)
            return

        # Templates
        if path == "/api/templates":
            if method == "GET":
                self._send_json({"items": db.list_templates()})
                return
            if method == "POST":
                tpl = db.create_template(self._read_json())
                self._send_json(tpl, 201)
                return

        m = re.match(r"^/api/templates/(\d+)$", path)
        if m:
            tid = int(m.group(1))
            if method in ("PUT", "PATCH"):
                tpl = db.update_template(tid, self._read_json())
                self._send_json(tpl) if tpl else self._send_error_json("Template not found", 404)
                return
            if method == "DELETE":
                ok = db.delete_template(tid)
                self._send_json({"deleted": True}) if ok else self._send_error_json("Template not found", 404)
                return

        # Tasks
        if path == "/api/tasks":
            if method == "GET":
                items = db.list_tasks(
                    status=first("status"),
                    source=first("source"),
                    priority=first("priority"),
                    q=first("q"),
                )
                self._send_json({"items": items})
                return
            if method == "POST":
                task = db.create_task(self._read_json())
                self._send_json(task, 201)
                return

        m = re.match(r"^/api/tasks/(\d+)$", path)
        if m:
            tid = int(m.group(1))
            if method in ("PUT", "PATCH"):
                task = db.update_task(tid, self._read_json())
                self._send_json(task) if task else self._send_error_json("Task not found", 404)
                return
            if method == "DELETE":
                ok = db.delete_task(tid)
                self._send_json({"deleted": True}) if ok else self._send_error_json("Task not found", 404)
                return

        # Bookmarks
        if path == "/api/bookmarks":
            if method == "GET":
                self._send_json({"items": db.list_bookmarks(status=first("status"), q=first("q"))})
                return
            if method == "POST":
                bm = db.create_bookmark(self._read_json())
                self._send_json(bm, 201)
                return

        m = re.match(r"^/api/bookmarks/(\d+)(/to-note)?$", path)
        if m:
            bid = int(m.group(1))
            if m.group(2) == "/to-note" and method == "POST":
                note = db.convert_bookmark_to_note(bid)
                self._send_json(note, 201) if note else self._send_error_json("Bookmark not found", 404)
                return
            if not m.group(2):
                if method in ("PUT", "PATCH"):
                    bm = db.update_bookmark(bid, self._read_json())
                    self._send_json(bm) if bm else self._send_error_json("Bookmark not found", 404)
                    return
                if method == "DELETE":
                    ok = db.delete_bookmark(bid)
                    self._send_json({"deleted": True}) if ok else self._send_error_json("Bookmark not found", 404)
                    return

        # Flashcards
        if path == "/api/flashcards/decks" and method == "GET":
            self._send_json({"items": db.list_decks()})
            return

        if path == "/api/flashcards":
            if method == "GET":
                nid_raw = first("note_id")
                items = db.list_flashcards(
                    deck=first("deck"),
                    due_only=self._parse_bool(qs, "due") is True,
                    note_id=int(nid_raw) if nid_raw.isdigit() else None,
                )
                self._send_json({"items": items})
                return
            if method == "POST":
                fc = db.create_flashcard(self._read_json())
                self._send_json(fc, 201)
                return

        m = re.match(r"^/api/flashcards/(\d+)(/review)?$", path)
        if m:
            cid = int(m.group(1))
            if m.group(2) == "/review" and method == "POST":
                body = self._read_json()
                card = db.review_flashcard(cid, int(body.get("rating", 3)))
                self._send_json(card) if card else self._send_error_json("Flashcard not found", 404)
                return
            if not m.group(2):
                if method in ("PUT", "PATCH"):
                    card = db.update_flashcard(cid, self._read_json())
                    self._send_json(card) if card else self._send_error_json("Flashcard not found", 404)
                    return
                if method == "DELETE":
                    ok = db.delete_flashcard(cid)
                    self._send_json({"deleted": True}) if ok else self._send_error_json("Flashcard not found", 404)
                    return

        # Settings, Maintenance, Export / Import, Seed
        if path == "/api/settings":
            if method == "GET":
                self._send_json(db.get_settings())
                return
            if method in ("PUT", "PATCH"):
                self._send_json(db.update_settings(self._read_json()))
                return

        if path == "/api/db/info" and method == "GET":
            self._send_json(db.get_db_info())
            return

        if path == "/api/db/rebuild" and method == "POST":
            self._send_json(db.rebuild_indexes())
            return

        if path == "/api/seed" and method == "POST":
            body = self._read_json()
            self._send_json(db.seed_sample_data(force=bool(body.get("force"))))
            return

        if path == "/api/export/json" and method == "GET":
            raw = json.dumps(db.export_json(), indent=2, ensure_ascii=False).encode("utf-8")
            stamp = dt.date.today().isoformat()
            self._send_bytes(
                raw, 200, "application/json; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="pkm-backup-{stamp}.json"'},
            )
            return

        if path == "/api/export/markdown.zip" and method == "GET":
            raw = db.export_markdown_zip()
            stamp = dt.date.today().isoformat()
            self._send_bytes(
                raw, 200, "application/zip",
                {"Content-Disposition": f'attachment; filename="pkm-vault-{stamp}.zip"'},
            )
            return

        if path == "/api/import/json" and method == "POST":
            body = self._read_json()
            result = db.import_json(body)
            self._send_json(result, 201)
            return

        if path == "/api/import/markdown" and method == "POST":
            body = self._read_json()
            files = body.get("files")
            folder_id = body.get("folder_id")
            if isinstance(files, list):
                created = []
                for f in files:
                    created.append(db.import_markdown_note(f.get("name", "imported.md"), f.get("content", ""), folder_id))
                self._send_json({"imported": len(created), "notes": [n["id"] for n in created]}, 201)
                return
            note = db.import_markdown_note(body.get("name", "imported.md"), body.get("content", ""), folder_id)
            self._send_json(note, 201)
            return

        self._send_error_json(f"Endpoint not found: {method} {path}", 404)


def main() -> None:
    default_db = resolve_db_path()
    parser = argparse.ArgumentParser(description="PKM — Personal Knowledge Management Web App (SQLite / Turso)")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--db", default=None, help=f"SQLite DB path (default: {default_db}, or Turso when env vars are set)")
    parser.add_argument("--seed", action="store_true", help="Seed sample notes if database is empty")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="Open browser automatically")
    args = parser.parse_args()

    db = PKMDatabase(args.db)
    if args.seed:
        res = db.seed_sample_data()
        if res.get("seeded"):
            print(f"Seeded starter knowledge vault ({res.get('notes_created')} notes).")

    server = PKMHTTPServer((args.host, args.port), db)
    url = f"http://{args.host}:{args.port}"
    print(f"PKM Knowledge Vault running at {url}")
    print(f"SQLite database: {Path(args.db).resolve()}")
    print("Press Ctrl+C to stop.")

    if args.open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
