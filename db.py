"""SQLite database layer for Personal Knowledge Management (PKM) System.

Zero-dependency implementation using Python's built-in sqlite3 module with:
- WAL journal mode & foreign key enforcement
- FTS5 full-text search with BM25 ranking & snippets
- Automatic [[Wikilink]] and #tag extraction & backlink graph indexing
- Automatic Markdown checkbox (- [ ] / - [x]) syncing to tasks table
- Note version snapshots, SM-2 spaced repetition flashcards, bookmarks,
  daily notes, templates, activity log, ZIP Markdown export, JSON backup/restore
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import re
import shutil
import sqlite3
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from turso import TursoConnection, get_turso_config, is_turso_configured

DEFAULT_DB_PATH = str(Path(__file__).resolve().parent / "pkm.db")


def _is_serverless_env() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))


def resolve_db_path(explicit_path: Optional[str] = None) -> str:
    """Resolve SQLite DB path for local and serverless environments."""
    if explicit_path:
        return str(explicit_path)

    env_path = os.environ.get("PKM_DB_PATH", "").strip()
    if env_path:
        return env_path

    default_parent = Path(DEFAULT_DB_PATH).parent
    if _is_serverless_env() or not os.access(default_parent, os.W_OK):
        tmp_path = Path("/tmp/pkm.db")
        if not tmp_path.exists():
            seed_path = Path(DEFAULT_DB_PATH)
            if seed_path.is_file():
                shutil.copy2(seed_path, tmp_path)
                try:
                    os.chmod(tmp_path, 0o644)
                except OSError:
                    pass
        return str(tmp_path)

    return DEFAULT_DB_PATH

NOTE_TYPES = ("note", "evergreen", "fleeting", "literature", "journal", "meeting", "project")
NOTE_STATUSES = ("seedling", "growing", "evergreen", "archived")
TASK_STATUSES = ("todo", "in_progress", "done")
TASK_PRIORITIES = ("low", "medium", "high")
BOOKMARK_STATUSES = ("inbox", "reading", "read")

WIKILINK_RE = re.compile(r"\[\[([^\]\|\r\n#]+)(?:#([^\]\|\r\n]+))?(?:\|([^\]\r\n]+))?\]\]")
INLINE_TAG_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[{,;:]))#([A-Za-z][A-Za-z0-9_/-]{0,48})")
TASK_LINE_RE = re.compile(r"^(\s*[-*+]\s+)\[([ xX])\]\s+(.+)$")
CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\r\n]+`")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def local_today() -> str:
    return dt.date.today().isoformat()


def slugify(text: str) -> str:
    s = text.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s or "untitled"


def strip_code(markdown: str) -> str:
    """Replace fenced and inline code with spaces of equal length (preserving newlines)."""
    def _blank(m: re.Match[str]) -> str:
        return "".join("\n" if ch == "\n" else " " for ch in m.group(0))

    cleaned = CODE_FENCE_RE.sub(_blank, markdown or "")
    cleaned = INLINE_CODE_RE.sub(_blank, cleaned)
    return cleaned


def count_words(text: str) -> int:
    cleaned = re.sub(r"```.*?```", " ", text or "", flags=re.DOTALL)
    cleaned = re.sub(r"[#*_`>\[\]\(\)|~\-]+", " ", cleaned)
    return len([w for w in cleaned.split() if w.strip()])


def make_summary(content: str, max_len: int = 180) -> str:
    lines = []
    in_code = False
    for line in (content or "").splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not s:
            continue
        if s.startswith("#"):
            continue
        s = re.sub(r"^\s*[-*+]\s+\[[ xX]\]\s+", "", s)
        s = re.sub(r"^\s*[-*+>]\s+", "", s)
        s = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", s)
        s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)
        s = re.sub(r"[*_`~]+", "", s)
        if s:
            lines.append(s)
        if sum(len(x) for x in lines) >= max_len:
            break
    summary = " ".join(lines).strip()
    if len(summary) > max_len:
        summary = summary[: max_len - 1].rstrip() + "…"
    return summary


def extract_wikilinks(content: str) -> List[Dict[str, str]]:
    """Extract [[Target|Alias]] links outside code blocks with short context snippets."""
    cleaned = strip_code(content or "")
    raw_lines = (content or "").splitlines()
    results: List[Dict[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for line_idx, line in enumerate(cleaned.splitlines()):
        for m in WIKILINK_RE.finditer(line):
            target = m.group(1).strip()
            alias = (m.group(3) or "").strip()
            if not target:
                continue
            key = (target.lower(), alias.lower())
            if key in seen:
                continue
            seen.add(key)
            ctx_line = raw_lines[line_idx].strip() if line_idx < len(raw_lines) else ""
            if len(ctx_line) > 220:
                ctx_line = ctx_line[:219].rstrip() + "…"
            results.append({"target": target, "alias": alias, "context": ctx_line})
    return results


def extract_inline_tags(content: str) -> List[str]:
    """Extract #tags outside code blocks and URL fragments."""
    cleaned = strip_code(content or "")
    # Remove markdown link targets (http://...#frag)
    cleaned = re.sub(r"\(https?://[^)\s]+\)", " ", cleaned)
    cleaned = re.sub(r"https?://\S+", " ", cleaned)
    tags: List[str] = []
    seen: set[str] = set()
    for line in cleaned.splitlines():
        if line.lstrip().startswith("#"):
            # Skip markdown headings
            if re.match(r"^\s*#{1,6}\s+", line):
                continue
        for m in INLINE_TAG_RE.finditer(line):
            tag = m.group(1).strip("/").lower()
            if tag and tag not in seen and not tag.isdigit():
                seen.add(tag)
                tags.append(tag)
    return tags


def extract_markdown_tasks(content: str) -> List[Dict[str, Any]]:
    """Extract `- [ ]` and `- [x]` lines outside fenced code blocks."""
    tasks: List[Dict[str, Any]] = []
    in_code = False
    for idx, line in enumerate((content or "").splitlines()):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = TASK_LINE_RE.match(line)
        if m:
            done = m.group(2).lower() == "x"
            text = m.group(3).strip()
            # Optional inline priority marker like !high / !low / #due:YYYY-MM-DD
            due = None
            due_m = re.search(r"@(\d{4}-\d{2}-\d{2})", text)
            if due_m:
                due = due_m.group(1)
            priority = "medium"
            if re.search(r"(?:^|\s)!(high|urgent)(?:\s|$)", text, re.I):
                priority = "high"
            elif re.search(r"(?:^|\s)!low(?:\s|$)", text, re.I):
                priority = "low"
            tasks.append({
                "line_index": idx,
                "title": text[:400],
                "status": "done" if done else "todo",
                "due_date": due,
                "priority": priority,
            })
    return tasks


def extract_due_from_inline(text: str) -> Optional[str]:
    m = re.search(r"@(\d{4}-\d{2}-\d{2})", text or "")
    return m.group(1) if m else None


def toggle_markdown_task_line(content: str, line_index: int, done: bool) -> Tuple[str, bool]:
    lines = (content or "").splitlines()
    if line_index < 0 or line_index >= len(lines):
        return content, False
    m = TASK_LINE_RE.match(lines[line_index])
    if not m:
        return content, False
    mark = "x" if done else " "
    lines[line_index] = f"{m.group(1)}[{mark}] {m.group(3)}"
    trailing = "\n" if (content or "").endswith("\n") else ""
    return "\n".join(lines) + trailing, True


class PKMDatabase:
    def __init__(self, db_path: Optional[str] = None, use_turso: Optional[bool] = None) -> None:
        if use_turso is True:
            cfg = get_turso_config()
            if not cfg:
                raise RuntimeError("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN must be set when use_turso=True")
            self.is_turso = True
            self._turso_url, self._turso_token = cfg
            self.db_path = f"turso:{self._turso_url}"
        elif use_turso is None and db_path is None and is_turso_configured():
            cfg = get_turso_config()
            assert cfg is not None
            self.is_turso = True
            self._turso_url, self._turso_token = cfg
            self.db_path = f"turso:{self._turso_url}"
        else:
            self.is_turso = False
            self._turso_url = ""
            self._turso_token = ""
            self.db_path = str(db_path if db_path is not None else resolve_db_path())
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._fts_enabled = True
        self.init_schema()

    @contextlib.contextmanager
    def connect(self):
        if self.is_turso:
            conn: Any = TursoConnection(self._turso_url, self._turso_token)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            return

        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if self.db_path != ":memory:":
            mode = "DELETE" if _is_serverless_env() else "WAL"
            conn.execute(f"PRAGMA journal_mode = {mode}")
            conn.execute("PRAGMA synchronous = NORMAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS folders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    parent_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
                    color TEXT NOT NULL DEFAULT '#6366f1',
                    icon TEXT NOT NULL DEFAULT 'folder',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_id);

                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    folder_id INTEGER REFERENCES folders(id) ON DELETE SET NULL,
                    note_type TEXT NOT NULL DEFAULT 'note',
                    status TEXT NOT NULL DEFAULT 'seedling',
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    is_favorite INTEGER NOT NULL DEFAULT 0,
                    is_archived INTEGER NOT NULL DEFAULT 0,
                    is_trashed INTEGER NOT NULL DEFAULT 0,
                    trashed_at TEXT,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    daily_date TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notes_folder ON notes(folder_id);
                CREATE INDEX IF NOT EXISTS idx_notes_title ON notes(title COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS idx_notes_updated ON notes(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_notes_type ON notes(note_type);
                CREATE INDEX IF NOT EXISTS idx_notes_status ON notes(status);
                CREATE INDEX IF NOT EXISTS idx_notes_daily ON notes(daily_date);
                CREATE INDEX IF NOT EXISTS idx_notes_trashed ON notes(is_trashed, is_archived);

                CREATE TABLE IF NOT EXISTS tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    color TEXT NOT NULL DEFAULT '#6366f1',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS note_tags (
                    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                    is_inline INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (note_id, tag_id)
                );
                CREATE INDEX IF NOT EXISTS idx_note_tags_tag ON note_tags(tag_id);

                CREATE TABLE IF NOT EXISTS note_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    target_note_id INTEGER REFERENCES notes(id) ON DELETE SET NULL,
                    target_title TEXT NOT NULL COLLATE NOCASE,
                    alias TEXT NOT NULL DEFAULT '',
                    context TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_note_links_source ON note_links(source_note_id);
                CREATE INDEX IF NOT EXISTS idx_note_links_target ON note_links(target_note_id);
                CREATE INDEX IF NOT EXISTS idx_note_links_title ON note_links(target_title COLLATE NOCASE);

                CREATE TABLE IF NOT EXISTS note_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'edit',
                    word_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_versions_note ON note_versions(note_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT NOT NULL DEFAULT '',
                    note_type TEXT NOT NULL DEFAULT 'note',
                    content TEXT NOT NULL DEFAULT '',
                    is_builtin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note_id INTEGER REFERENCES notes(id) ON DELETE CASCADE,
                    line_index INTEGER,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'todo',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    due_date TEXT,
                    source TEXT NOT NULL DEFAULT 'standalone',
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_date);
                CREATE INDEX IF NOT EXISTS idx_tasks_note ON tasks(note_id);

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    excerpt TEXT NOT NULL DEFAULT '',
                    comment TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'inbox',
                    note_id INTEGER REFERENCES notes(id) ON DELETE SET NULL,
                    is_favorite INTEGER NOT NULL DEFAULT 0,
                    tags TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bookmarks_status ON bookmarks(status);

                CREATE TABLE IF NOT EXISTS flashcards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note_id INTEGER REFERENCES notes(id) ON DELETE SET NULL,
                    front TEXT NOT NULL,
                    back TEXT NOT NULL,
                    deck TEXT NOT NULL DEFAULT 'General',
                    ease_factor REAL NOT NULL DEFAULT 2.5,
                    interval_days INTEGER NOT NULL DEFAULT 0,
                    repetitions INTEGER NOT NULL DEFAULT 0,
                    lapses INTEGER NOT NULL DEFAULT 0,
                    due_date TEXT NOT NULL,
                    last_reviewed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_flashcards_due ON flashcards(due_date);
                CREATE INDEX IF NOT EXISTS idx_flashcards_deck ON flashcards(deck);
                CREATE INDEX IF NOT EXISTS idx_flashcards_note ON flashcards(note_id);

                CREATE TABLE IF NOT EXISTS review_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    flashcard_id INTEGER NOT NULL REFERENCES flashcards(id) ON DELETE CASCADE,
                    rating INTEGER NOT NULL,
                    interval_before INTEGER NOT NULL,
                    interval_after INTEGER NOT NULL,
                    reviewed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    entity_id INTEGER,
                    note_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_activity_date ON activity_log(note_date);

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._ensure_default_settings(conn)
            self._ensure_builtin_templates(conn)
            # Initialize FTS5 separately so engines without FTS5 fall back to LIKE search cleanly.
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                        title,
                        content,
                        summary,
                        tags_text,
                        tokenize='unicode61 remove_diacritics 2'
                    )
                    """
                )
                row = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='notes_fts'"
                ).fetchone()
                if row and "content=''" in (row["sql"] or ""):
                    conn.execute("DROP TABLE notes_fts")
                    conn.execute(
                        """
                        CREATE VIRTUAL TABLE notes_fts USING fts5(
                            title,
                            content,
                            summary,
                            tags_text,
                            tokenize='unicode61 remove_diacritics 2'
                        )
                        """
                    )
                    self._rebuild_fts_conn(conn)
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False

    def _ensure_default_settings(self, conn: sqlite3.Connection) -> None:
        defaults = {
            "theme": "light",
            "editor_mode": "split",
            "font_size": "15",
            "auto_snapshot": "true",
            "vault_name": "Personal Knowledge Vault",
            "daily_folder": "Journal",
            "default_note_type": "note",
            "show_right_panel": "true",
        }
        now = utc_now()
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, now),
            )

    def _ensure_builtin_templates(self, conn: sqlite3.Connection) -> None:
        now = utc_now()
        builtins = [
            (
                "Daily Note",
                "Structured daily journal with priorities, log, and evening reflection.",
                "journal",
                "# {{date}}\n\n> [!NOTE] Daily Focus\n> What is the **one thing** that will make today a win?\n\n## Top Priorities\n- [ ] \n- [ ] \n- [ ] \n\n## Interstitial Log\n- **09:00** — \n\n## Notes & Ideas\n\n\n## Evening Reflection\n- **What went well:** \n- **What I learned:** \n- **Grateful for:** \n",
            ),
            (
                "Evergreen Concept",
                "Atomic Zettelkasten note expressing one durable idea in your own words.",
                "evergreen",
                "# {{title}}\n\n**Core Idea:** \n\n## Explanation\nWrite this idea clearly in your own words so your future self understands it without external context.\n\n## Examples\n- \n\n## Counter-Arguments / Nuances\n- \n\n## Connections\n- Builds on: [[]]\n- Related to: [[]]\n- Contrasts with: [[]]\n\n#evergreen\n",
            ),
            (
                "Literature Note",
                "Capture key takeaways, quotes, and reflections from a book, paper, or article.",
                "literature",
                "# {{title}}\n\n- **Author / Source:** \n- **Link:** \n- **Date Read:** {{date}}\n- **Status:** Reading\n\n## Summary in 3 Sentences\n1. \n2. \n3. \n\n## Key Highlights & Quotes\n> \n\n## My Thoughts & Atomic Ideas\n- \n\n## Action Items\n- [ ] Distill key ideas into evergreen notes\n\n#literature #reading\n",
            ),
            (
                "Meeting Notes",
                "Agenda, discussion summary, decisions made, and tracked action items.",
                "meeting",
                "# {{title}}\n\n- **Date:** {{date}}\n- **Attendees:** \n- **Goal:** \n\n## Agenda\n1. \n2. \n\n## Discussion Notes\n- \n\n## Decisions Made\n- \n\n## Action Items\n- [ ]  @{{date}}\n\n#meeting\n",
            ),
            (
                "Project Brief",
                "Scope, milestones, resources, and linked reference notes for an active project.",
                "project",
                "# {{title}}\n\n> [!IMPORTANT] Outcome\n> Define what \"done\" looks like in one sentence.\n\n## Why This Matters\n\n\n## Milestones\n- [ ] Phase 1 — Research & scope\n- [ ] Phase 2 — Build & iterate\n- [ ] Phase 3 — Review & ship\n\n## Key Resources & Linked Notes\n- \n\n## Risks & Open Questions\n- \n\n#project\n",
            ),
            (
                "Weekly Review",
                "Reflect on wins, clear open loops, review notes, and plan next week.",
                "journal",
                "# Weekly Review — {{date}}\n\n## Wins & Highlights\n- \n\n## Open Loops Cleared\n- [ ] Review fleeting notes and promote or archive\n- [ ] Clear overdue tasks\n- [ ] Review reading inbox bookmarks\n- [ ] Process due flashcards\n\n## Knowledge Synthesized This Week\n- \n\n## Focus for Next Week\n1. \n2. \n3. \n\n#review #weekly\n",
            ),
        ]
        for name, desc, ntype, content in builtins:
            conn.execute(
                """
                INSERT OR IGNORE INTO templates (name, description, note_type, content, is_builtin, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (name, desc, ntype, content, now, now),
            )

    # ------------------------------------------------------------------
    # Internal Sync Helpers
    # ------------------------------------------------------------------

    def _log_activity(self, conn: sqlite3.Connection, event_type: str, entity_type: str, entity_id: Optional[int]) -> None:
        conn.execute(
            "INSERT INTO activity_log (event_type, entity_type, entity_id, note_date, created_at) VALUES (?, ?, ?, ?, ?)",
            (event_type, entity_type, entity_id, local_today(), utc_now()),
        )

    def _unique_slug(self, conn: sqlite3.Connection, title: str, exclude_id: Optional[int] = None) -> str:
        base = slugify(title)
        slug = base
        counter = 2
        while True:
            if exclude_id is not None:
                row = conn.execute("SELECT id FROM notes WHERE slug = ? AND id != ?", (slug, exclude_id)).fetchone()
            else:
                row = conn.execute("SELECT id FROM notes WHERE slug = ?", (slug,)).fetchone()
            if not row:
                return slug
            slug = f"{base}-{counter}"
            counter += 1

    def _get_or_create_tag(self, conn: sqlite3.Connection, tag_name: str, color: str = "#6366f1") -> int:
        clean = tag_name.strip().lstrip("#").strip("/").lower()
        row = conn.execute("SELECT id FROM tags WHERE name = ?", (clean,)).fetchone()
        if row:
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO tags (name, color, created_at) VALUES (?, ?, ?)",
            (clean, color, utc_now()),
        )
        return int(cur.lastrowid)

    def _delete_note_fts(self, conn: Any, note_id: int) -> None:
        if not self._fts_enabled:
            return
        try:
            conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (note_id,))
        except sqlite3.OperationalError:
            self._fts_enabled = False

    def _sync_note_fts(self, conn: Any, note_id: int) -> None:
        if not self._fts_enabled:
            return
        try:
            conn.execute("DELETE FROM notes_fts WHERE rowid = ?", (note_id,))
            row = conn.execute(
                "SELECT id, title, content, summary, is_trashed FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
            if not row or row["is_trashed"]:
                return
            tag_rows = conn.execute(
                """
                SELECT t.name FROM tags t
                JOIN note_tags nt ON nt.tag_id = t.id
                WHERE nt.note_id = ?
                """,
                (note_id,),
            ).fetchall()
            tags_text = " ".join(r["name"] for r in tag_rows)
            conn.execute(
                "INSERT INTO notes_fts (rowid, title, content, summary, tags_text) VALUES (?, ?, ?, ?, ?)",
                (note_id, row["title"], row["content"], row["summary"], tags_text),
            )
        except sqlite3.OperationalError:
            self._fts_enabled = False

    def _rebuild_fts_conn(self, conn: Any) -> int:
        if not self._fts_enabled:
            return 0
        try:
            conn.execute("DELETE FROM notes_fts")
            rows = conn.execute("SELECT id FROM notes WHERE is_trashed = 0").fetchall()
            for r in rows:
                self._sync_note_fts(conn, int(r["id"]))
            return len(rows)
        except sqlite3.OperationalError:
            self._fts_enabled = False
            return 0

    def _sync_note_tags(
        self,
        conn: sqlite3.Connection,
        note_id: int,
        content: str,
        explicit_tags: Optional[List[str]] = None,
    ) -> None:
        inline_tags = set(extract_inline_tags(content))
        if explicit_tags is None:
            # Preserve existing explicit (non-inline) tags
            prev = conn.execute(
                """
                SELECT t.name FROM tags t
                JOIN note_tags nt ON nt.tag_id = t.id
                WHERE nt.note_id = ? AND nt.is_inline = 0
                """,
                (note_id,),
            ).fetchall()
            explicit_set = {r["name"].lower() for r in prev}
        else:
            explicit_set = {t.strip().lstrip("#").strip("/").lower() for t in explicit_tags if t.strip()}

        conn.execute("DELETE FROM note_tags WHERE note_id = ?", (note_id,))
        for tname in sorted(explicit_set):
            tid = self._get_or_create_tag(conn, tname)
            conn.execute(
                "INSERT OR IGNORE INTO note_tags (note_id, tag_id, is_inline) VALUES (?, ?, 0)",
                (note_id, tid),
            )
        for tname in sorted(inline_tags - explicit_set):
            tid = self._get_or_create_tag(conn, tname)
            conn.execute(
                "INSERT OR IGNORE INTO note_tags (note_id, tag_id, is_inline) VALUES (?, ?, 1)",
                (note_id, tid),
            )
        # Clean up unused tags that aren't assigned to any notes
        conn.execute(
            "DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM note_tags)"
        )

    def _resolve_target_note_id(self, conn: sqlite3.Connection, target: str) -> Optional[int]:
        row = conn.execute(
            """
            SELECT id FROM notes
            WHERE is_trashed = 0 AND (lower(title) = lower(?) OR lower(slug) = lower(?))
            ORDER BY id ASC LIMIT 1
            """,
            (target, slugify(target)),
        ).fetchone()
        return int(row["id"]) if row else None

    def _sync_note_links(self, conn: sqlite3.Connection, note_id: int, content: str) -> None:
        conn.execute("DELETE FROM note_links WHERE source_note_id = ?", (note_id,))
        now = utc_now()
        for link in extract_wikilinks(content):
            target_id = self._resolve_target_note_id(conn, link["target"])
            if target_id == note_id:
                continue
            conn.execute(
                """
                INSERT INTO note_links (source_note_id, target_note_id, target_title, alias, context, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (note_id, target_id, link["target"], link["alias"], link["context"], now),
            )

    def _resolve_incoming_links_for_note(self, conn: sqlite3.Connection, note_id: int, title: str, slug: str) -> None:
        conn.execute(
            """
            UPDATE note_links
            SET target_note_id = ?
            WHERE source_note_id != ?
              AND (lower(target_title) = lower(?) OR lower(target_title) = lower(?))
            """,
            (note_id, note_id, title, slug),
        )

    def _sync_note_tasks(self, conn: sqlite3.Connection, note_id: int, content: str, is_trashed: int = 0) -> None:
        conn.execute("DELETE FROM tasks WHERE note_id = ? AND source = 'note'", (note_id,))
        if is_trashed:
            return
        now = utc_now()
        for t in extract_markdown_tasks(content):
            completed_at = now if t["status"] == "done" else None
            conn.execute(
                """
                INSERT INTO tasks (note_id, line_index, title, status, priority, due_date, source, completed_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'note', ?, ?, ?)
                """,
                (note_id, t["line_index"], t["title"], t["status"], t["priority"], t["due_date"], completed_at, now, now),
            )

    def _maybe_save_version(
        self,
        conn: sqlite3.Connection,
        note_id: int,
        old_title: str,
        old_content: str,
        new_title: str,
        new_content: str,
        reason: str = "edit",
        force: bool = False,
    ) -> None:
        if not force:
            s_row = conn.execute("SELECT value FROM settings WHERE key = 'auto_snapshot'").fetchone()
            if s_row and s_row["value"] == "false":
                return
            if old_title == new_title and old_content == new_content:
                return
            # Avoid noisy snapshots on rapid keystroke autosaves: wait >= 10 minutes or >= 120 char delta
            last = conn.execute(
                "SELECT content, title, created_at FROM note_versions WHERE note_id = ? ORDER BY id DESC LIMIT 1",
                (note_id,),
            ).fetchone()
            if last:
                delta = abs(len(new_content) - len(old_content))
                try:
                    last_ts = dt.datetime.fromisoformat(last["created_at"].replace("Z", "+00:00"))
                    age_sec = (dt.datetime.now(dt.timezone.utc) - last_ts).total_seconds()
                except ValueError:
                    age_sec = 9999
                if age_sec < 600 and delta < 120 and old_title == new_title:
                    return
        conn.execute(
            """
            INSERT INTO note_versions (note_id, title, content, reason, word_count, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (note_id, old_title, old_content, reason, count_words(old_content), utc_now()),
        )
        # Keep up to 40 snapshots per note
        conn.execute(
            """
            DELETE FROM note_versions
            WHERE note_id = ? AND id NOT IN (
                SELECT id FROM note_versions WHERE note_id = ? ORDER BY id DESC LIMIT 40
            )
            """,
            (note_id, note_id),
        )

    def _hydrate_note(self, conn: sqlite3.Connection, row: sqlite3.Row, include_content: bool = True) -> Dict[str, Any]:
        nid = int(row["id"])
        tags = [
            {"name": r["name"], "color": r["color"], "is_inline": bool(r["is_inline"])}
            for r in conn.execute(
                """
                SELECT t.name, t.color, nt.is_inline
                FROM tags t JOIN note_tags nt ON nt.tag_id = t.id
                WHERE nt.note_id = ? ORDER BY t.name
                """,
                (nid,),
            ).fetchall()
        ]
        folder_name = None
        folder_color = None
        if row["folder_id"] is not None:
            fr = conn.execute("SELECT name, color FROM folders WHERE id = ?", (row["folder_id"],)).fetchone()
            if fr:
                folder_name = fr["name"]
                folder_color = fr["color"]
        backlink_count = conn.execute(
            """
            SELECT COUNT(DISTINCT nl.source_note_id) AS c
            FROM note_links nl
            JOIN notes n ON n.id = nl.source_note_id
            WHERE nl.target_note_id = ? AND n.is_trashed = 0
            """,
            (nid,),
        ).fetchone()["c"]
        outlink_count = conn.execute(
            "SELECT COUNT(*) AS c FROM note_links WHERE source_note_id = ?",
            (nid,),
        ).fetchone()["c"]
        data: Dict[str, Any] = {
            "id": nid,
            "slug": row["slug"],
            "title": row["title"],
            "summary": row["summary"],
            "folder_id": row["folder_id"],
            "folder_name": folder_name,
            "folder_color": folder_color,
            "note_type": row["note_type"],
            "status": row["status"],
            "is_pinned": bool(row["is_pinned"]),
            "is_favorite": bool(row["is_favorite"]),
            "is_archived": bool(row["is_archived"]),
            "is_trashed": bool(row["is_trashed"]),
            "trashed_at": row["trashed_at"],
            "word_count": row["word_count"],
            "daily_date": row["daily_date"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "tags": [t["name"] for t in tags],
            "tag_details": tags,
            "backlink_count": int(backlink_count),
            "outlink_count": int(outlink_count),
        }
        if include_content:
            data["content"] = row["content"]
        return data

    # ------------------------------------------------------------------
    # Folders
    # ------------------------------------------------------------------

    def list_folders(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT f.*,
                    (SELECT COUNT(*) FROM notes n WHERE n.folder_id = f.id AND n.is_trashed = 0 AND n.is_archived = 0) AS note_count
                FROM folders f
                ORDER BY f.sort_order ASC, lower(f.name) ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def create_folder(self, name: str, parent_id: Optional[int] = None, color: str = "#6366f1", icon: str = "folder") -> Dict[str, Any]:
        name = (name or "").strip()
        if not name:
            raise ValueError("Folder name is required")
        with self.connect() as conn:
            if parent_id is not None:
                parent = conn.execute("SELECT id FROM folders WHERE id = ?", (parent_id,)).fetchone()
                if not parent:
                    raise ValueError("Parent folder not found")
            cur = conn.execute(
                "INSERT INTO folders (name, parent_id, color, icon, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, parent_id, color or "#6366f1", icon or "folder", utc_now()),
            )
            fid = int(cur.lastrowid)
            row = conn.execute("SELECT *, 0 AS note_count FROM folders WHERE id = ?", (fid,)).fetchone()
            return dict(row)

    def update_folder(self, folder_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
            if not row:
                return None
            name = (data.get("name", row["name"]) or "").strip()
            if not name:
                raise ValueError("Folder name cannot be empty")
            parent_id = data.get("parent_id", row["parent_id"])
            if parent_id == folder_id:
                raise ValueError("A folder cannot be its own parent")
            color = data.get("color", row["color"]) or "#6366f1"
            icon = data.get("icon", row["icon"]) or "folder"
            conn.execute(
                "UPDATE folders SET name = ?, parent_id = ?, color = ?, icon = ? WHERE id = ?",
                (name, parent_id, color, icon, folder_id),
            )
            updated = conn.execute(
                """
                SELECT f.*,
                    (SELECT COUNT(*) FROM notes n WHERE n.folder_id = f.id AND n.is_trashed = 0 AND n.is_archived = 0) AS note_count
                FROM folders f WHERE f.id = ?
                """,
                (folder_id,),
            ).fetchone()
            return dict(updated)

    def delete_folder(self, folder_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Notes CRUD
    # ------------------------------------------------------------------

    def list_notes(
        self,
        q: str = "",
        folder_id: Optional[str] = None,
        tag: str = "",
        note_type: str = "",
        status: str = "",
        favorite: Optional[bool] = None,
        pinned: Optional[bool] = None,
        archived: bool = False,
        trashed: bool = False,
        sort_by: str = "updated_at",
        sort_dir: str = "desc",
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit or 200), 500))
        offset = max(0, int(offset or 0))
        allowed_sort = {
            "updated_at": "n.updated_at",
            "created_at": "n.created_at",
            "title": "lower(n.title)",
            "word_count": "n.word_count",
        }
        order_col = allowed_sort.get(sort_by, "n.updated_at")
        order_dir = "ASC" if str(sort_dir).lower() == "asc" else "DESC"

        where = ["n.is_trashed = ?"]
        params: List[Any] = [1 if trashed else 0]

        if not trashed:
            where.append("n.is_archived = ?")
            params.append(1 if archived else 0)

        if folder_id == "none":
            where.append("n.folder_id IS NULL")
        elif folder_id is not None and str(folder_id).strip() != "":
            where.append("n.folder_id = ?")
            params.append(int(folder_id))

        if tag:
            where.append(
                "EXISTS (SELECT 1 FROM note_tags nt JOIN tags t ON t.id = nt.tag_id WHERE nt.note_id = n.id AND lower(t.name) = lower(?))"
            )
            params.append(tag.strip().lstrip("#"))

        if note_type:
            where.append("n.note_type = ?")
            params.append(note_type)

        if status:
            where.append("n.status = ?")
            params.append(status)

        if favorite is True:
            where.append("n.is_favorite = 1")
        if pinned is True:
            where.append("n.is_pinned = 1")

        snippets: Dict[int, str] = {}
        with self.connect() as conn:
            if q and q.strip():
                used_fts = False
                if self._fts_enabled:
                    fts_q = self._build_fts_query(q.strip())
                    try:
                        fts_rows = conn.execute(
                            """
                            SELECT rowid, bm25(notes_fts, 10.0, 2.0, 4.0, 6.0) AS score,
                                   snippet(notes_fts, 1, '<mark>', '</mark>', '…', 18) AS snip
                            FROM notes_fts
                            WHERE notes_fts MATCH ?
                            ORDER BY score ASC
                            LIMIT 300
                            """,
                            (fts_q,),
                        ).fetchall()
                        match_ids = [int(r["rowid"]) for r in fts_rows]
                        snippets = {int(r["rowid"]): r["snip"] for r in fts_rows}
                        used_fts = True
                        if not match_ids:
                            return {"items": [], "total": 0}
                        placeholders = ",".join("?" for _ in match_ids)
                        where.append(f"n.id IN ({placeholders})")
                        params.extend(match_ids)
                    except sqlite3.OperationalError:
                        used_fts = False
                if not used_fts:
                    like = f"%{q.strip()}%"
                    where.append("(n.title LIKE ? OR n.content LIKE ?)")
                    params.extend([like, like])

            where_sql = " AND ".join(where)
            total = conn.execute(f"SELECT COUNT(*) AS c FROM notes n WHERE {where_sql}", params).fetchone()["c"]
            rows = conn.execute(
                f"""
                SELECT n.* FROM notes n
                WHERE {where_sql}
                ORDER BY n.is_pinned DESC, {order_col} {order_dir}
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()
            items = []
            for r in rows:
                item = self._hydrate_note(conn, r, include_content=False)
                if int(r["id"]) in snippets:
                    item["snippet"] = snippets[int(r["id"])]
                items.append(item)
            return {"items": items, "total": int(total)}

    def _build_fts_query(self, raw: str) -> str:
        tokens = re.findall(r"[A-Za-z0-9_]+", raw)
        if not tokens:
            return '""'
        return " ".join(f'"{t}"*' for t in tokens[:10])

    def search_global(self, q: str, limit: int = 25) -> Dict[str, Any]:
        q = (q or "").strip()
        if not q:
            return {"notes": [], "tasks": [], "bookmarks": [], "flashcards": [], "tags": []}
        limit = max(1, min(limit, 50))
        notes_res = self.list_notes(q=q, limit=limit)
        like = f"%{q}%"
        with self.connect() as conn:
            tasks = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT t.*, n.title AS note_title
                    FROM tasks t LEFT JOIN notes n ON n.id = t.note_id
                    WHERE t.title LIKE ?
                    ORDER BY CASE WHEN t.status = 'done' THEN 1 ELSE 0 END, t.updated_at DESC
                    LIMIT ?
                    """,
                    (like, limit),
                ).fetchall()
            ]
            bookmarks = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM bookmarks
                    WHERE title LIKE ? OR url LIKE ? OR excerpt LIKE ? OR comment LIKE ? OR tags LIKE ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (like, like, like, like, like, limit),
                ).fetchall()
            ]
            flashcards = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT f.*, n.title AS note_title
                    FROM flashcards f LEFT JOIN notes n ON n.id = f.note_id
                    WHERE f.front LIKE ? OR f.back LIKE ? OR f.deck LIKE ?
                    ORDER BY f.updated_at DESC LIMIT ?
                    """,
                    (like, like, like, limit),
                ).fetchall()
            ]
            tags = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT t.id, t.name, t.color, COUNT(nt.note_id) AS note_count
                    FROM tags t LEFT JOIN note_tags nt ON nt.tag_id = t.id
                    WHERE t.name LIKE ?
                    GROUP BY t.id
                    ORDER BY note_count DESC, t.name ASC LIMIT 15
                    """,
                    (like,),
                ).fetchall()
            ]
            return {
                "notes": notes_res["items"],
                "tasks": tasks,
                "bookmarks": bookmarks,
                "flashcards": flashcards,
                "tags": tags,
            }

    def get_note(self, note_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return None
            note = self._hydrate_note(conn, row, include_content=True)
            note["connections"] = self._get_note_connections_conn(conn, note_id, row["title"])
            note["version_count"] = conn.execute(
                "SELECT COUNT(*) AS c FROM note_versions WHERE note_id = ?", (note_id,)
            ).fetchone()["c"]
            return note

    def get_note_by_title(self, title: str) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM notes WHERE is_trashed = 0 AND (lower(title) = lower(?) OR lower(slug) = lower(?)) LIMIT 1",
                (title.strip(), slugify(title)),
            ).fetchone()
            if not row:
                return None
            return self.get_note(int(row["id"]))

    def create_note(self, data: Dict[str, Any]) -> Dict[str, Any]:
        title = (data.get("title") or "Untitled Note").strip() or "Untitled Note"
        content = str(data.get("content") or "")
        folder_id = data.get("folder_id")
        if folder_id in ("", "none"):
            folder_id = None
        note_type = data.get("note_type") or "note"
        if note_type not in NOTE_TYPES:
            note_type = "note"
        status = data.get("status") or "seedling"
        if status not in NOTE_STATUSES:
            status = "seedling"
        is_pinned = 1 if data.get("is_pinned") else 0
        is_favorite = 1 if data.get("is_favorite") else 0
        daily_date = data.get("daily_date") or None
        explicit_tags = data.get("tags") if isinstance(data.get("tags"), list) else None

        now = data.get("created_at") or utc_now()
        updated = data.get("updated_at") or now
        summary = data.get("summary") or make_summary(content)
        wc = count_words(content)

        with self.connect() as conn:
            if folder_id is not None:
                folder_id = int(folder_id)
                if not conn.execute("SELECT id FROM folders WHERE id = ?", (folder_id,)).fetchone():
                    folder_id = None
            slug = self._unique_slug(conn, title)
            cur = conn.execute(
                """
                INSERT INTO notes (
                    slug, title, content, summary, folder_id, note_type, status,
                    is_pinned, is_favorite, is_archived, is_trashed, word_count,
                    daily_date, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
                """,
                (
                    slug, title, content, summary, folder_id, note_type, status,
                    is_pinned, is_favorite, wc, daily_date, now, updated,
                ),
            )
            nid = int(cur.lastrowid)
            self._sync_note_tags(conn, nid, content, explicit_tags)
            self._sync_note_links(conn, nid, content)
            self._resolve_incoming_links_for_note(conn, nid, title, slug)
            self._sync_note_tasks(conn, nid, content, 0)
            self._sync_note_fts(conn, nid)
            self._log_activity(conn, "create", "note", nid)
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (nid,)).fetchone()
            note = self._hydrate_note(conn, row, include_content=True)
            note["connections"] = self._get_note_connections_conn(conn, nid, title)
            note["version_count"] = 0
            return note

    def update_note(self, note_id: int, data: Dict[str, Any], force_snapshot: bool = False) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return None

            old_title = row["title"]
            old_content = row["content"]
            title = (data.get("title", old_title) or "").strip() or old_title
            content = data.get("content", old_content)
            if content is None:
                content = old_content
            content = str(content)

            folder_id = data["folder_id"] if "folder_id" in data else row["folder_id"]
            if folder_id in ("", "none"):
                folder_id = None
            elif folder_id is not None:
                folder_id = int(folder_id)
                if not conn.execute("SELECT id FROM folders WHERE id = ?", (folder_id,)).fetchone():
                    folder_id = None

            note_type = data.get("note_type", row["note_type"])
            if note_type not in NOTE_TYPES:
                note_type = row["note_type"]
            status = data.get("status", row["status"])
            if status not in NOTE_STATUSES:
                status = row["status"]

            is_pinned = int(bool(data["is_pinned"])) if "is_pinned" in data else row["is_pinned"]
            is_favorite = int(bool(data["is_favorite"])) if "is_favorite" in data else row["is_favorite"]
            is_archived = int(bool(data["is_archived"])) if "is_archived" in data else row["is_archived"]
            is_trashed = int(bool(data["is_trashed"])) if "is_trashed" in data else row["is_trashed"]
            trashed_at = row["trashed_at"]
            if "is_trashed" in data:
                trashed_at = utc_now() if is_trashed else None

            slug = self._unique_slug(conn, title, exclude_id=note_id) if title != old_title else row["slug"]
            summary = make_summary(content)
            wc = count_words(content)
            now = utc_now()

            self._maybe_save_version(
                conn, note_id, old_title, old_content, title, content,
                reason=data.get("snapshot_reason", "edit"),
                force=force_snapshot,
            )

            conn.execute(
                """
                UPDATE notes SET
                    slug = ?, title = ?, content = ?, summary = ?, folder_id = ?,
                    note_type = ?, status = ?, is_pinned = ?, is_favorite = ?,
                    is_archived = ?, is_trashed = ?, trashed_at = ?, word_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    slug, title, content, summary, folder_id,
                    note_type, status, is_pinned, is_favorite,
                    is_archived, is_trashed, trashed_at, wc, now, note_id,
                ),
            )

            explicit_tags = data.get("tags") if "tags" in data and isinstance(data["tags"], list) else None
            self._sync_note_tags(conn, note_id, content, explicit_tags)
            self._sync_note_links(conn, note_id, content)
            if title != old_title or slug != row["slug"]:
                self._resolve_incoming_links_for_note(conn, note_id, title, slug)
            if is_trashed != row["is_trashed"]:
                # Update links pointing to this note
                if is_trashed:
                    conn.execute("UPDATE note_links SET target_note_id = NULL WHERE target_note_id = ?", (note_id,))
                else:
                    self._resolve_incoming_links_for_note(conn, note_id, title, slug)
            self._sync_note_tasks(conn, note_id, content, is_trashed)
            self._sync_note_fts(conn, note_id)
            if old_content != content or old_title != title:
                self._log_activity(conn, "update", "note", note_id)

            updated = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
            note = self._hydrate_note(conn, updated, include_content=True)
            note["connections"] = self._get_note_connections_conn(conn, note_id, title)
            note["version_count"] = conn.execute(
                "SELECT COUNT(*) AS c FROM note_versions WHERE note_id = ?", (note_id,)
            ).fetchone()["c"]
            return note

    def delete_note(self, note_id: int, permanent: bool = False) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT id, is_trashed FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return False
            if permanent or row["is_trashed"]:
                self._delete_note_fts(conn, note_id)
                conn.execute("UPDATE note_links SET target_note_id = NULL WHERE target_note_id = ?", (note_id,))
                conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
                conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM note_tags)")
            else:
                conn.execute(
                    "UPDATE notes SET is_trashed = 1, is_pinned = 0, trashed_at = ?, updated_at = ? WHERE id = ?",
                    (utc_now(), utc_now(), note_id),
                )
                self._delete_note_fts(conn, note_id)
                conn.execute("DELETE FROM tasks WHERE note_id = ? AND source = 'note'", (note_id,))
                conn.execute("UPDATE note_links SET target_note_id = NULL WHERE target_note_id = ?", (note_id,))
            return True

    def empty_trash(self) -> int:
        with self.connect() as conn:
            rows = conn.execute("SELECT id FROM notes WHERE is_trashed = 1").fetchall()
            for r in rows:
                self._delete_note_fts(conn, int(r["id"]))
            cur = conn.execute("DELETE FROM notes WHERE is_trashed = 1")
            conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM note_tags)")
            return cur.rowcount

    def toggle_task_in_note(self, note_id: int, line_index: int, done: bool) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT content FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return None
            new_content, changed = toggle_markdown_task_line(row["content"], line_index, done)
            if not changed:
                return self.get_note(note_id)
        return self.update_note(note_id, {"content": new_content})

    # ------------------------------------------------------------------
    # Links, Backlinks, Unlinked Mentions & Knowledge Graph
    # ------------------------------------------------------------------

    def _get_note_connections_conn(self, conn: sqlite3.Connection, note_id: int, title: str) -> Dict[str, Any]:
        outgoing = [
            {
                "target_note_id": r["target_note_id"],
                "target_title": r["resolved_title"] or r["target_title"],
                "link_text": r["target_title"],
                "alias": r["alias"],
                "exists": r["target_note_id"] is not None,
                "note_type": r["note_type"],
            }
            for r in conn.execute(
                """
                SELECT nl.target_note_id, nl.target_title, nl.alias,
                       n.title AS resolved_title, n.note_type
                FROM note_links nl
                LEFT JOIN notes n ON n.id = nl.target_note_id AND n.is_trashed = 0
                WHERE nl.source_note_id = ?
                ORDER BY lower(COALESCE(n.title, nl.target_title))
                """,
                (note_id,),
            ).fetchall()
        ]
        backlinks = [
            {
                "source_note_id": int(r["source_note_id"]),
                "title": r["title"],
                "note_type": r["note_type"],
                "updated_at": r["updated_at"],
                "context": r["context"],
            }
            for r in conn.execute(
                """
                SELECT nl.source_note_id, n.title, n.note_type, n.updated_at, nl.context
                FROM note_links nl
                JOIN notes n ON n.id = nl.source_note_id
                WHERE nl.target_note_id = ? AND n.is_trashed = 0
                ORDER BY n.updated_at DESC
                """,
                (note_id,),
            ).fetchall()
        ]
        # Unlinked mentions: other notes containing the exact title (case-insensitive) without a link to this note
        unlinked: List[Dict[str, Any]] = []
        if len(title.strip()) >= 3:
            linked_src = {b["source_note_id"] for b in backlinks}
            pat = re.compile(rf"(?<!\[\[)\b{re.escape(title.strip())}\b(?!\]\])", re.IGNORECASE)
            candidates = conn.execute(
                """
                SELECT id, title, content, note_type, updated_at
                FROM notes
                WHERE id != ? AND is_trashed = 0 AND is_archived = 0
                  AND lower(content) LIKE ?
                ORDER BY updated_at DESC LIMIT 40
                """,
                (note_id, f"%{title.strip().lower()}%"),
            ).fetchall()
            for c in candidates:
                cid = int(c["id"])
                if cid in linked_src:
                    continue
                cleaned = strip_code(c["content"])
                m = pat.search(cleaned)
                if m:
                    start = max(0, m.start() - 50)
                    end = min(len(c["content"]), m.end() + 70)
                    snippet = c["content"][start:end].replace("\n", " ").strip()
                    unlinked.append({
                        "source_note_id": cid,
                        "title": c["title"],
                        "note_type": c["note_type"],
                        "context": ("…" if start > 0 else "") + snippet + ("…" if end < len(c["content"]) else ""),
                    })
                if len(unlinked) >= 12:
                    break

        return {"outgoing": outgoing, "backlinks": backlinks, "unlinked_mentions": unlinked}

    def link_unlinked_mention(self, source_note_id: int, target_note_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            src = conn.execute("SELECT content FROM notes WHERE id = ?", (source_note_id,)).fetchone()
            tgt = conn.execute("SELECT title FROM notes WHERE id = ?", (target_note_id,)).fetchone()
            if not src or not tgt:
                return None
            title = tgt["title"].strip()
            pat = re.compile(rf"(?<!\[\[)\b({re.escape(title)})\b(?!\]\])", re.IGNORECASE)
            new_content, n = pat.subn(lambda m: f"[[{title}]]" if m.group(1).lower() == title.lower() else f"[[{title}|{m.group(1)}]]", src["content"], count=1)
            if n == 0:
                return self.get_note(source_note_id)
        return self.update_note(source_note_id, {"content": new_content})

    def get_graph_data(
        self,
        center_id: Optional[int] = None,
        depth: int = 1,
        folder_id: Optional[int] = None,
        tag: str = "",
        include_orphans: bool = True,
        include_unresolved: bool = False,
    ) -> Dict[str, Any]:
        with self.connect() as conn:
            query = "SELECT id, title, folder_id, note_type, status, word_count, is_favorite FROM notes WHERE is_trashed = 0 AND is_archived = 0"
            params: List[Any] = []
            if folder_id is not None:
                query += " AND folder_id = ?"
                params.append(folder_id)
            if tag:
                query += " AND EXISTS (SELECT 1 FROM note_tags nt JOIN tags t ON t.id = nt.tag_id WHERE nt.note_id = notes.id AND lower(t.name) = lower(?))"
                params.append(tag.lstrip("#"))
            note_rows = conn.execute(query, params).fetchall()
            folders = {int(r["id"]): dict(r) for r in conn.execute("SELECT id, name, color FROM folders").fetchall()}

            note_ids = {int(r["id"]) for r in note_rows}
            link_rows = conn.execute(
                """
                SELECT source_note_id, target_note_id, target_title
                FROM note_links
                WHERE source_note_id IN (SELECT id FROM notes WHERE is_trashed = 0 AND is_archived = 0)
                """
            ).fetchall()

            edges: List[Dict[str, Any]] = []
            seen_edges: set[Tuple[Any, Any]] = set()
            unresolved_nodes: Dict[str, Dict[str, Any]] = {}
            degree: Dict[Any, int] = {nid: 0 for nid in note_ids}

            for lr in link_rows:
                src = int(lr["source_note_id"])
                tgt = int(lr["target_note_id"]) if lr["target_note_id"] is not None else None
                if tgt is not None:
                    if src not in note_ids or tgt not in note_ids:
                        continue
                    key = (min(src, tgt), max(src, tgt))
                    if key in seen_edges:
                        continue
                    seen_edges.add(key)
                    edges.append({"source": src, "target": tgt, "resolved": True})
                    degree[src] = degree.get(src, 0) + 1
                    degree[tgt] = degree.get(tgt, 0) + 1
                elif include_unresolved and src in note_ids:
                    uid = f"missing:{lr['target_title'].lower()}"
                    if uid not in unresolved_nodes:
                        unresolved_nodes[uid] = {
                            "id": uid,
                            "label": lr["target_title"],
                            "note_type": "missing",
                            "folder_name": "Unresolved",
                            "color": "#94a3b8",
                            "degree": 0,
                            "resolved": False,
                        }
                    key = (src, uid)
                    if key not in seen_edges:
                        seen_edges.add(key)
                        edges.append({"source": src, "target": uid, "resolved": False})
                        degree[src] = degree.get(src, 0) + 1
                        unresolved_nodes[uid]["degree"] += 1

            nodes_map: Dict[Any, Dict[str, Any]] = {}
            for r in note_rows:
                nid = int(r["id"])
                deg = degree.get(nid, 0)
                if not include_orphans and deg == 0 and center_id != nid:
                    continue
                finfo = folders.get(r["folder_id"]) if r["folder_id"] is not None else None
                nodes_map[nid] = {
                    "id": nid,
                    "label": r["title"],
                    "note_type": r["note_type"],
                    "status": r["status"],
                    "folder_id": r["folder_id"],
                    "folder_name": finfo["name"] if finfo else "Inbox",
                    "color": finfo["color"] if finfo else "#64748b",
                    "word_count": r["word_count"],
                    "is_favorite": bool(r["is_favorite"]),
                    "degree": deg,
                    "resolved": True,
                }
            for uid, udata in unresolved_nodes.items():
                nodes_map[uid] = udata

            edges = [e for e in edges if e["source"] in nodes_map and e["target"] in nodes_map]

            if center_id is not None and center_id in nodes_map:
                depth = max(1, min(int(depth), 3))
                keep = {center_id}
                frontier = {center_id}
                adj: Dict[Any, set[Any]] = {}
                for e in edges:
                    adj.setdefault(e["source"], set()).add(e["target"])
                    adj.setdefault(e["target"], set()).add(e["source"])
                for _ in range(depth):
                    nxt: set[Any] = set()
                    for n in frontier:
                        nxt |= adj.get(n, set())
                    keep |= nxt
                    frontier = nxt
                nodes_map = {k: v for k, v in nodes_map.items() if k in keep}
                edges = [e for e in edges if e["source"] in keep and e["target"] in keep]

            return {"nodes": list(nodes_map.values()), "edges": edges}

    # ------------------------------------------------------------------
    # Versions / History
    # ------------------------------------------------------------------

    def list_versions(self, note_id: int) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, note_id, title, reason, word_count, created_at FROM note_versions WHERE note_id = ? ORDER BY id DESC",
                (note_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_version(self, version_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM note_versions WHERE id = ?", (version_id,)).fetchone()
            return dict(row) if row else None

    def restore_version(self, note_id: int, version_id: int) -> Optional[Dict[str, Any]]:
        ver = self.get_version(version_id)
        if not ver or int(ver["note_id"]) != note_id:
            return None
        return self.update_note(
            note_id,
            {"title": ver["title"], "content": ver["content"], "snapshot_reason": "before-restore"},
            force_snapshot=True,
        )

    def create_manual_snapshot(self, note_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT title, content FROM notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                return None
            cur = conn.execute(
                "INSERT INTO note_versions (note_id, title, content, reason, word_count, created_at) VALUES (?, ?, ?, 'manual', ?, ?)",
                (note_id, row["title"], row["content"], count_words(row["content"]), utc_now()),
            )
            vid = int(cur.lastrowid)
            return dict(conn.execute("SELECT * FROM note_versions WHERE id = ?", (vid,)).fetchone())

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    def list_tags(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.id, t.name, t.color,
                    COUNT(CASE WHEN n.is_trashed = 0 AND n.is_archived = 0 THEN 1 END) AS note_count
                FROM tags t
                LEFT JOIN note_tags nt ON nt.tag_id = t.id
                LEFT JOIN notes n ON n.id = nt.note_id
                GROUP BY t.id
                ORDER BY note_count DESC, lower(t.name) ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_tag(self, tag_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                return None
            name = (data.get("name", row["name"]) or "").strip().lstrip("#").lower()
            color = data.get("color", row["color"]) or "#6366f1"
            conn.execute("UPDATE tags SET name = ?, color = ? WHERE id = ?", (name, color, tag_id))
            updated = conn.execute("SELECT * FROM tags WHERE id = ?", (tag_id,)).fetchone()
            return dict(updated)

    # ------------------------------------------------------------------
    # Daily Notes & Calendar
    # ------------------------------------------------------------------

    def get_or_create_daily_note(self, date_str: Optional[str] = None) -> Dict[str, Any]:
        target_date = (date_str or local_today()).strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date):
            raise ValueError("Date must be YYYY-MM-DD")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM notes WHERE is_trashed = 0 AND (daily_date = ? OR lower(title) = lower(?)) LIMIT 1",
                (target_date, target_date),
            ).fetchone()
            if row:
                existing_id = int(row["id"])
            else:
                existing_id = None
        if existing_id is not None:
            return self.get_note(existing_id)  # type: ignore

        with self.connect() as conn:
            tpl = conn.execute("SELECT content FROM templates WHERE name = 'Daily Note' LIMIT 1").fetchone()
            content = tpl["content"] if tpl else f"# {target_date}\n\n## Priorities\n- [ ] \n\n## Notes\n\n"
            content = content.replace("{{date}}", target_date).replace("{{title}}", target_date)
            folder = conn.execute("SELECT id FROM folders WHERE lower(name) = 'journal' LIMIT 1").fetchone()
            if folder:
                folder_id = int(folder["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO folders (name, color, icon, created_at) VALUES ('Journal', '#0ea5e9', 'calendar', ?)",
                    (utc_now(),),
                )
                folder_id = int(cur.lastrowid)

        return self.create_note({
            "title": target_date,
            "content": content,
            "folder_id": folder_id,
            "note_type": "journal",
            "status": "growing",
            "daily_date": target_date,
            "tags": ["daily"],
        })

    def get_calendar_month(self, year: int, month: int) -> Dict[str, Any]:
        prefix = f"{year:04d}-{month:02d}-"
        with self.connect() as conn:
            daily_rows = conn.execute(
                """
                SELECT id, title, daily_date, word_count
                FROM notes
                WHERE is_trashed = 0 AND daily_date LIKE ?
                """,
                (prefix + "%",),
            ).fetchall()
            created_rows = conn.execute(
                """
                SELECT substr(created_at, 1, 10) AS d, COUNT(*) AS c
                FROM notes
                WHERE is_trashed = 0 AND created_at LIKE ?
                GROUP BY d
                """,
                (prefix + "%",),
            ).fetchall()
            task_rows = conn.execute(
                """
                SELECT due_date AS d, COUNT(*) AS c,
                       SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END) AS done_c
                FROM tasks
                WHERE due_date LIKE ?
                GROUP BY due_date
                """,
                (prefix + "%",),
            ).fetchall()
            days: Dict[str, Dict[str, Any]] = {}
            for r in daily_rows:
                d = r["daily_date"]
                days.setdefault(d, {"has_daily": False, "daily_note_id": None, "word_count": 0, "notes_created": 0, "tasks_due": 0, "tasks_done": 0})
                days[d]["has_daily"] = True
                days[d]["daily_note_id"] = int(r["id"])
                days[d]["word_count"] = int(r["word_count"])
            for r in created_rows:
                d = r["d"]
                days.setdefault(d, {"has_daily": False, "daily_note_id": None, "word_count": 0, "notes_created": 0, "tasks_due": 0, "tasks_done": 0})
                days[d]["notes_created"] = int(r["c"])
            for r in task_rows:
                d = r["d"]
                days.setdefault(d, {"has_daily": False, "daily_note_id": None, "word_count": 0, "notes_created": 0, "tasks_due": 0, "tasks_done": 0})
                days[d]["tasks_due"] = int(r["c"])
                days[d]["tasks_done"] = int(r["done_c"] or 0)
            return {"year": year, "month": month, "days": days}

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def list_templates(self) -> List[Dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM templates ORDER BY is_builtin DESC, lower(name) ASC").fetchall()
            return [dict(r) for r in rows]

    def create_template(self, data: Dict[str, Any]) -> Dict[str, Any]:
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("Template name is required")
        note_type = data.get("note_type") if data.get("note_type") in NOTE_TYPES else "note"
        now = utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO templates (name, description, note_type, content, is_builtin, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (name, data.get("description", ""), note_type, data.get("content", ""), now, now),
            )
            row = conn.execute("SELECT * FROM templates WHERE id = ?", (int(cur.lastrowid),)).fetchone()
            return dict(row)

    def update_template(self, template_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            if not row:
                return None
            name = (data.get("name", row["name"]) or "").strip() or row["name"]
            note_type = data.get("note_type", row["note_type"])
            if note_type not in NOTE_TYPES:
                note_type = row["note_type"]
            conn.execute(
                "UPDATE templates SET name = ?, description = ?, note_type = ?, content = ?, updated_at = ? WHERE id = ?",
                (name, data.get("description", row["description"]), note_type, data.get("content", row["content"]), utc_now(), template_id),
            )
            return dict(conn.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone())

    def delete_template(self, template_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM templates WHERE id = ?", (template_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Tasks (Standalone + Synced from Note Checkboxes)
    # ------------------------------------------------------------------

    def list_tasks(self, status: str = "", source: str = "", priority: str = "", q: str = "") -> List[Dict[str, Any]]:
        where = ["1=1"]
        params: List[Any] = []
        if status:
            where.append("t.status = ?")
            params.append(status)
        if source:
            where.append("t.source = ?")
            params.append(source)
        if priority:
            where.append("t.priority = ?")
            params.append(priority)
        if q:
            where.append("t.title LIKE ?")
            params.append(f"%{q}%")
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT t.*, n.title AS note_title
                FROM tasks t
                LEFT JOIN notes n ON n.id = t.note_id
                WHERE {' AND '.join(where)}
                ORDER BY
                    CASE t.status WHEN 'in_progress' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END,
                    CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END,
                    t.due_date ASC,
                    CASE t.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                    t.id DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        title = (data.get("title") or "").strip()
        if not title:
            raise ValueError("Task title is required")
        status = data.get("status") if data.get("status") in TASK_STATUSES else "todo"
        priority = data.get("priority") if data.get("priority") in TASK_PRIORITIES else "medium"
        due_date = data.get("due_date") or None
        note_id = int(data["note_id"]) if data.get("note_id") else None
        now = utc_now()
        completed_at = now if status == "done" else None
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (note_id, line_index, title, status, priority, due_date, source, completed_at, created_at, updated_at)
                VALUES (?, NULL, ?, ?, ?, ?, 'standalone', ?, ?, ?)
                """,
                (note_id, title, status, priority, due_date, completed_at, now, now),
            )
            tid = int(cur.lastrowid)
            self._log_activity(conn, "create", "task", tid)
            row = conn.execute(
                "SELECT t.*, n.title AS note_title FROM tasks t LEFT JOIN notes n ON n.id = t.note_id WHERE t.id = ?",
                (tid,),
            ).fetchone()
            return dict(row)

    def update_task(self, task_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return None
            new_status = data.get("status", row["status"])
            if new_status not in TASK_STATUSES:
                new_status = row["status"]
            new_title = (data.get("title", row["title"]) or "").strip() or row["title"]
            new_priority = data.get("priority", row["priority"])
            if new_priority not in TASK_PRIORITIES:
                new_priority = row["priority"]
            new_due = data["due_date"] if "due_date" in data else row["due_date"]
            if new_due == "":
                new_due = None
            now = utc_now()
            completed_at = now if new_status == "done" else None

            source = row["source"]
            note_id = row["note_id"]
            line_index = row["line_index"]

            conn.execute(
                """
                UPDATE tasks SET title = ?, status = ?, priority = ?, due_date = ?, completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_status, new_priority, new_due, completed_at, now, task_id),
            )
            if new_status == "done" and row["status"] != "done":
                self._log_activity(conn, "complete", "task", task_id)

        # If linked to a markdown checkbox in a note, mirror completion state back into the note
        if source == "note" and note_id is not None and line_index is not None and "status" in data:
            self.toggle_task_in_note(int(note_id), int(line_index), new_status == "done")
            with self.connect() as conn:
                refreshed = conn.execute(
                    """
                    SELECT t.*, n.title AS note_title FROM tasks t
                    LEFT JOIN notes n ON n.id = t.note_id
                    WHERE t.note_id = ? AND t.line_index = ? AND t.source = 'note'
                    """,
                    (note_id, line_index),
                ).fetchone()
                if refreshed:
                    return dict(refreshed)

        with self.connect() as conn:
            updated = conn.execute(
                "SELECT t.*, n.title AS note_title FROM tasks t LEFT JOIN notes n ON n.id = t.note_id WHERE t.id = ?",
                (task_id,),
            ).fetchone()
            return dict(updated) if updated else None

    def delete_task(self, task_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Bookmarks / Reading Inbox
    # ------------------------------------------------------------------

    def list_bookmarks(self, status: str = "", q: str = "") -> List[Dict[str, Any]]:
        where = ["1=1"]
        params: List[Any] = []
        if status == "favorite":
            where.append("b.is_favorite = 1")
        elif status:
            where.append("b.status = ?")
            params.append(status)
        if q:
            like = f"%{q}%"
            where.append("(b.title LIKE ? OR b.url LIKE ? OR b.excerpt LIKE ? OR b.tags LIKE ? OR b.author LIKE ?)")
            params.extend([like, like, like, like, like])
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT b.*, n.title AS note_title
                FROM bookmarks b LEFT JOIN notes n ON n.id = b.note_id
                WHERE {' AND '.join(where)}
                ORDER BY b.is_favorite DESC, b.updated_at DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def create_bookmark(self, data: Dict[str, Any]) -> Dict[str, Any]:
        title = (data.get("title") or "").strip()
        url = (data.get("url") or "").strip()
        if not title or not url:
            raise ValueError("Bookmark title and URL are required")
        status = data.get("status") if data.get("status") in BOOKMARK_STATUSES else "inbox"
        now = utc_now()
        tags = data.get("tags", "")
        if isinstance(tags, list):
            tags = ", ".join(t.strip().lstrip("#") for t in tags if t.strip())
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO bookmarks (title, url, author, excerpt, comment, status, note_id, is_favorite, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title, url, data.get("author", ""), data.get("excerpt", ""),
                    data.get("comment", ""), status, data.get("note_id") or None,
                    1 if data.get("is_favorite") else 0, tags, now, now,
                ),
            )
            bid = int(cur.lastrowid)
            row = conn.execute("SELECT b.*, n.title AS note_title FROM bookmarks b LEFT JOIN notes n ON n.id = b.note_id WHERE b.id = ?", (bid,)).fetchone()
            return dict(row)

    def update_bookmark(self, bookmark_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
            if not row:
                return None
            status = data.get("status", row["status"])
            if status not in BOOKMARK_STATUSES:
                status = row["status"]
            tags = data.get("tags", row["tags"])
            if isinstance(tags, list):
                tags = ", ".join(t.strip().lstrip("#") for t in tags if t.strip())
            conn.execute(
                """
                UPDATE bookmarks SET
                    title = ?, url = ?, author = ?, excerpt = ?, comment = ?,
                    status = ?, note_id = ?, is_favorite = ?, tags = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    (data.get("title", row["title"]) or "").strip() or row["title"],
                    (data.get("url", row["url"]) or "").strip() or row["url"],
                    data.get("author", row["author"]),
                    data.get("excerpt", row["excerpt"]),
                    data.get("comment", row["comment"]),
                    status,
                    data.get("note_id", row["note_id"]),
                    int(bool(data["is_favorite"])) if "is_favorite" in data else row["is_favorite"],
                    tags,
                    utc_now(),
                    bookmark_id,
                ),
            )
            updated = conn.execute("SELECT b.*, n.title AS note_title FROM bookmarks b LEFT JOIN notes n ON n.id = b.note_id WHERE b.id = ?", (bookmark_id,)).fetchone()
            return dict(updated)

    def delete_bookmark(self, bookmark_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))
            return cur.rowcount > 0

    def convert_bookmark_to_note(self, bookmark_id: int) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            bm = conn.execute("SELECT * FROM bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
            if not bm:
                return None
            folder = conn.execute("SELECT id FROM folders WHERE lower(name) IN ('literature', 'reading', 'references') LIMIT 1").fetchone()
            folder_id = int(folder["id"]) if folder else None
        tags = [t.strip() for t in (bm["tags"] or "").split(",") if t.strip()]
        if "literature" not in tags:
            tags.append("literature")
        lines = [
            f"# {bm['title']}",
            "",
            f"- **Source:** [{bm['url']}]({bm['url']})",
        ]
        if bm["author"]:
            lines.append(f"- **Author:** {bm['author']}")
        lines.append(f"- **Captured:** {local_today()}")
        lines.append("")
        if bm["excerpt"]:
            lines.extend(["## Highlights & Excerpt", f"> {bm['excerpt']}", ""])
        if bm["comment"]:
            lines.extend(["## My Notes", bm["comment"], ""])
        lines.extend(["## Atomic Takeaways", "- ", "", "## Action Items", "- [ ] Synthesize key idea into an evergreen note", ""])
        note = self.create_note({
            "title": bm["title"],
            "content": "\n".join(lines),
            "folder_id": folder_id,
            "note_type": "literature",
            "status": "growing",
            "tags": tags,
        })
        self.update_bookmark(bookmark_id, {"note_id": note["id"], "status": "read"})
        return note

    # ------------------------------------------------------------------
    # Flashcards (SM-2 Spaced Repetition)
    # ------------------------------------------------------------------

    def list_flashcards(self, deck: str = "", due_only: bool = False, note_id: Optional[int] = None) -> List[Dict[str, Any]]:
        where = ["1=1"]
        params: List[Any] = []
        if deck:
            where.append("f.deck = ?")
            params.append(deck)
        if due_only:
            where.append("f.due_date <= ?")
            params.append(local_today())
        if note_id is not None:
            where.append("f.note_id = ?")
            params.append(note_id)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*, n.title AS note_title
                FROM flashcards f LEFT JOIN notes n ON n.id = f.note_id
                WHERE {' AND '.join(where)}
                ORDER BY f.due_date ASC, f.id ASC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def list_decks(self) -> List[Dict[str, Any]]:
        today = local_today()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT deck,
                    COUNT(*) AS total,
                    SUM(CASE WHEN due_date <= ? THEN 1 ELSE 0 END) AS due_count,
                    SUM(CASE WHEN repetitions >= 3 THEN 1 ELSE 0 END) AS mastered_count
                FROM flashcards
                GROUP BY deck
                ORDER BY lower(deck) ASC
                """,
                (today,),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_flashcard(self, data: Dict[str, Any]) -> Dict[str, Any]:
        front = (data.get("front") or "").strip()
        back = (data.get("back") or "").strip()
        if not front or not back:
            raise ValueError("Flashcard front and back are required")
        deck = (data.get("deck") or "General").strip() or "General"
        note_id = int(data["note_id"]) if data.get("note_id") else None
        due_date = data.get("due_date") or local_today()
        now = utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO flashcards (note_id, front, back, deck, ease_factor, interval_days, repetitions, lapses, due_date, created_at, updated_at)
                VALUES (?, ?, ?, ?, 2.5, 0, 0, 0, ?, ?, ?)
                """,
                (note_id, front, back, deck, due_date, now, now),
            )
            fid = int(cur.lastrowid)
            row = conn.execute("SELECT f.*, n.title AS note_title FROM flashcards f LEFT JOIN notes n ON n.id = f.note_id WHERE f.id = ?", (fid,)).fetchone()
            return dict(row)

    def update_flashcard(self, card_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM flashcards WHERE id = ?", (card_id,)).fetchone()
            if not row:
                return None
            front = (data.get("front", row["front"]) or "").strip() or row["front"]
            back = (data.get("back", row["back"]) or "").strip() or row["back"]
            deck = (data.get("deck", row["deck"]) or "General").strip() or "General"
            conn.execute(
                "UPDATE flashcards SET front = ?, back = ?, deck = ?, updated_at = ? WHERE id = ?",
                (front, back, deck, utc_now(), card_id),
            )
            updated = conn.execute("SELECT f.*, n.title AS note_title FROM flashcards f LEFT JOIN notes n ON n.id = f.note_id WHERE f.id = ?", (card_id,)).fetchone()
            return dict(updated)

    def delete_flashcard(self, card_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM flashcards WHERE id = ?", (card_id,))
            return cur.rowcount > 0

    def review_flashcard(self, card_id: int, rating: int) -> Optional[Dict[str, Any]]:
        """Apply SM-2 scheduling algorithm. rating: 1=Again, 2=Hard, 3=Good, 4=Easy."""
        rating = max(1, min(4, int(rating)))
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM flashcards WHERE id = ?", (card_id,)).fetchone()
            if not row:
                return None
            ef = float(row["ease_factor"])
            interval = int(row["interval_days"])
            reps = int(row["repetitions"])
            lapses = int(row["lapses"])

            if rating == 1:  # Again
                reps = 0
                lapses += 1
                new_interval = 1
                ef = max(1.3, ef - 0.2)
            elif rating == 2:  # Hard
                reps = reps + 1 if reps > 0 else 1
                new_interval = 1 if interval == 0 else max(1, round(interval * 1.2))
                ef = max(1.3, ef - 0.15)
            elif rating == 3:  # Good
                if reps == 0:
                    new_interval = 1
                elif reps == 1:
                    new_interval = 6
                else:
                    new_interval = max(1, round(interval * ef))
                reps += 1
            else:  # Easy
                if reps == 0:
                    new_interval = 4
                elif reps == 1:
                    new_interval = 10
                else:
                    new_interval = max(1, round(interval * ef * 1.3))
                reps += 1
                ef = min(3.2, ef + 0.15)

            due_date = (dt.date.today() + dt.timedelta(days=new_interval)).isoformat()
            now = utc_now()
            conn.execute(
                """
                UPDATE flashcards SET
                    ease_factor = ?, interval_days = ?, repetitions = ?, lapses = ?,
                    due_date = ?, last_reviewed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (round(ef, 3), new_interval, reps, lapses, due_date, now, now, card_id),
            )
            conn.execute(
                "INSERT INTO review_logs (flashcard_id, rating, interval_before, interval_after, reviewed_at) VALUES (?, ?, ?, ?, ?)",
                (card_id, rating, interval, new_interval, now),
            )
            self._log_activity(conn, "review", "flashcard", card_id)
            updated = conn.execute("SELECT f.*, n.title AS note_title FROM flashcards f LEFT JOIN notes n ON n.id = f.note_id WHERE f.id = ?", (card_id,)).fetchone()
            return dict(updated)

    # ------------------------------------------------------------------
    # Dashboard, Stats & Health
    # ------------------------------------------------------------------

    def get_dashboard(self) -> Dict[str, Any]:
        today = local_today()
        with self.connect() as conn:
            total_notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE is_trashed = 0 AND is_archived = 0").fetchone()["c"]
            archived_notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE is_trashed = 0 AND is_archived = 1").fetchone()["c"]
            trashed_notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE is_trashed = 1").fetchone()["c"]
            evergreen_notes = conn.execute("SELECT COUNT(*) AS c FROM notes WHERE is_trashed = 0 AND is_archived = 0 AND (note_type = 'evergreen' OR status = 'evergreen')").fetchone()["c"]
            total_words = conn.execute("SELECT COALESCE(SUM(word_count), 0) AS s FROM notes WHERE is_trashed = 0").fetchone()["s"]
            total_links = conn.execute("SELECT COUNT(*) AS c FROM note_links WHERE target_note_id IS NOT NULL").fetchone()["c"]
            pending_tasks = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE status != 'done'").fetchone()["c"]
            overdue_tasks = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE status != 'done' AND due_date IS NOT NULL AND due_date < ?", (today,)).fetchone()["c"]
            due_cards = conn.execute("SELECT COUNT(*) AS c FROM flashcards WHERE due_date <= ?", (today,)).fetchone()["c"]
            total_cards = conn.execute("SELECT COUNT(*) AS c FROM flashcards").fetchone()["c"]
            inbox_bookmarks = conn.execute("SELECT COUNT(*) AS c FROM bookmarks WHERE status = 'inbox'").fetchone()["c"]

            # Knowledge health
            orphans = [
                dict(r) for r in conn.execute(
                    """
                    SELECT id, title, note_type, updated_at FROM notes n
                    WHERE n.is_trashed = 0 AND n.is_archived = 0
                      AND NOT EXISTS (SELECT 1 FROM note_links nl WHERE nl.source_note_id = n.id AND nl.target_note_id IS NOT NULL)
                      AND NOT EXISTS (SELECT 1 FROM note_links nl WHERE nl.target_note_id = n.id)
                    ORDER BY n.updated_at ASC LIMIT 8
                    """
                ).fetchall()
            ]
            unresolved = [
                dict(r) for r in conn.execute(
                    """
                    SELECT target_title, COUNT(*) AS ref_count
                    FROM note_links
                    WHERE target_note_id IS NULL
                    GROUP BY lower(target_title)
                    ORDER BY ref_count DESC, lower(target_title) ASC
                    LIMIT 10
                    """
                ).fetchall()
            ]

            pinned_rows = conn.execute(
                "SELECT * FROM notes WHERE is_trashed = 0 AND is_archived = 0 AND (is_pinned = 1 OR is_favorite = 1) ORDER BY is_pinned DESC, updated_at DESC LIMIT 8"
            ).fetchall()
            recent_rows = conn.execute(
                "SELECT * FROM notes WHERE is_trashed = 0 AND is_archived = 0 ORDER BY updated_at DESC LIMIT 8"
            ).fetchall()
            random_row = conn.execute(
                "SELECT * FROM notes WHERE is_trashed = 0 AND is_archived = 0 AND word_count > 10 ORDER BY RANDOM() LIMIT 1"
            ).fetchone()

            # 28-day activity series
            start_day = dt.date.today() - dt.timedelta(days=27)
            act_rows = conn.execute(
                "SELECT note_date, COUNT(*) AS c FROM activity_log WHERE note_date >= ? GROUP BY note_date",
                (start_day.isoformat(),),
            ).fetchall()
            act_map = {r["note_date"]: int(r["c"]) for r in act_rows}
            activity_28d = []
            for i in range(28):
                d = (start_day + dt.timedelta(days=i)).isoformat()
                activity_28d.append({"date": d, "count": act_map.get(d, 0)})

            # Streak calculation
            active_dates = {
                r["note_date"]
                for r in conn.execute("SELECT DISTINCT note_date FROM activity_log ORDER BY note_date DESC LIMIT 120").fetchall()
            }
            streak = 0
            cursor = dt.date.today()
            if cursor.isoformat() not in active_dates:
                cursor -= dt.timedelta(days=1)
            while cursor.isoformat() in active_dates:
                streak += 1
                cursor -= dt.timedelta(days=1)

            type_counts = [
                dict(r) for r in conn.execute(
                    "SELECT note_type, COUNT(*) AS count FROM notes WHERE is_trashed = 0 AND is_archived = 0 GROUP BY note_type ORDER BY count DESC"
                ).fetchall()
            ]
            tags_top = [
                dict(r) for r in conn.execute(
                    """
                    SELECT t.name, t.color, COUNT(nt.note_id) AS count
                    FROM tags t JOIN note_tags nt ON nt.tag_id = t.id
                    JOIN notes n ON n.id = nt.note_id
                    WHERE n.is_trashed = 0 AND n.is_archived = 0
                    GROUP BY t.id ORDER BY count DESC LIMIT 18
                    """
                ).fetchall()
            ]
            upcoming_tasks = [
                dict(r) for r in conn.execute(
                    """
                    SELECT t.*, n.title AS note_title FROM tasks t
                    LEFT JOIN notes n ON n.id = t.note_id
                    WHERE t.status != 'done'
                    ORDER BY CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END, t.due_date ASC,
                             CASE t.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END
                    LIMIT 6
                    """
                ).fetchall()
            ]

            return {
                "stats": {
                    "total_notes": int(total_notes),
                    "archived_notes": int(archived_notes),
                    "trashed_notes": int(trashed_notes),
                    "evergreen_notes": int(evergreen_notes),
                    "total_words": int(total_words),
                    "total_links": int(total_links),
                    "pending_tasks": int(pending_tasks),
                    "overdue_tasks": int(overdue_tasks),
                    "due_cards": int(due_cards),
                    "total_cards": int(total_cards),
                    "inbox_bookmarks": int(inbox_bookmarks),
                    "streak_days": int(streak),
                },
                "pinned_notes": [self._hydrate_note(conn, r, include_content=False) for r in pinned_rows],
                "recent_notes": [self._hydrate_note(conn, r, include_content=False) for r in recent_rows],
                "random_note": self._hydrate_note(conn, random_row, include_content=False) if random_row else None,
                "orphans": orphans,
                "unresolved_links": unresolved,
                "activity_28d": activity_28d,
                "type_counts": type_counts,
                "top_tags": tags_top,
                "upcoming_tasks": upcoming_tasks,
            }

    # ------------------------------------------------------------------
    # Settings & Maintenance
    # ------------------------------------------------------------------

    def get_settings(self) -> Dict[str, str]:
        with self.connect() as conn:
            return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}

    def update_settings(self, data: Dict[str, Any]) -> Dict[str, str]:
        now = utc_now()
        with self.connect() as conn:
            for k, v in data.items():
                if not isinstance(k, str) or len(k) > 60:
                    continue
                val = json.dumps(v) if isinstance(v, (dict, list)) else str(v).lower() if isinstance(v, bool) else str(v)
                conn.execute(
                    """
                    INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, val, now),
                )
        return self.get_settings()

    def get_db_info(self) -> Dict[str, Any]:
        size_bytes = (
            os.path.getsize(self.db_path)
            if not self.is_turso and self.db_path != ":memory:" and os.path.exists(self.db_path)
            else 0
        )
        with self.connect() as conn:
            tables = {}
            for tbl in ("folders", "notes", "tags", "note_links", "note_versions", "templates", "tasks", "bookmarks", "flashcards", "review_logs"):
                tables[tbl] = int(conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()["c"])
            return {
                "backend": "turso" if self.is_turso else "sqlite",
                "db_path": self.db_path,
                "size_bytes": size_bytes,
                "fts_enabled": self._fts_enabled,
                "sqlite_version": "turso-http" if self.is_turso else sqlite3.sqlite_version,
                "tables": tables,
            }

    def rebuild_indexes(self) -> Dict[str, Any]:
        with self.connect() as conn:
            indexed = self._rebuild_fts_conn(conn)
            # Re-sync all links & tasks
            rows = conn.execute("SELECT id, title, slug, content, is_trashed FROM notes").fetchall()
            for r in rows:
                if not r["is_trashed"]:
                    self._sync_note_links(conn, int(r["id"]), r["content"])
                    self._sync_note_tasks(conn, int(r["id"]), r["content"], 0)
            if not self.is_turso and self.db_path != ":memory:":
                conn.execute("VACUUM")
            return {"indexed_notes": indexed, "status": "ok"}

    def migrate_from_sqlite(self, source_sqlite_path: str) -> Dict[str, int]:
        """Copy all rows from a local SQLite database file into this database (idempotent)."""
        src = sqlite3.connect(source_sqlite_path)
        src.row_factory = sqlite3.Row
        table_order = (
            "folders",
            "notes",
            "tags",
            "note_tags",
            "note_links",
            "note_versions",
            "templates",
            "tasks",
            "bookmarks",
            "flashcards",
            "review_logs",
            "activity_log",
            "settings",
        )
        counts: Dict[str, int] = {}
        try:
            statements: List[Tuple[str, Sequence[Any]]] = []
            for table in table_order:
                exists = src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone()
                if not exists:
                    continue
                rows = src.execute(f"SELECT * FROM {table}").fetchall()
                counts[table] = len(rows)
                if not rows:
                    continue
                cols = rows[0].keys()
                col_list = ", ".join(cols)
                placeholders = ", ".join("?" for _ in cols)
                verb = "INSERT OR REPLACE" if table == "settings" else "INSERT OR IGNORE"
                sql = f"{verb} INTO {table} ({col_list}) VALUES ({placeholders})"
                for r in rows:
                    statements.append((sql, tuple(r[c] for c in cols)))

            with self.connect() as conn:
                if hasattr(conn, "execute_batch"):
                    conn.execute_batch(statements)
                else:
                    for sql, params in statements:
                        conn.execute(sql, params)
                self._rebuild_fts_conn(conn)
            return counts
        finally:
            src.close()

    # ------------------------------------------------------------------
    # Export / Import
    # ------------------------------------------------------------------

    def export_json(self) -> Dict[str, Any]:
        with self.connect() as conn:
            return {
                "version": "1.0",
                "exported_at": utc_now(),
                "folders": [dict(r) for r in conn.execute("SELECT * FROM folders ORDER BY id").fetchall()],
                "notes": [
                    dict(r) | {
                        "tags": [
                            tr["name"]
                            for tr in conn.execute(
                                "SELECT t.name FROM tags t JOIN note_tags nt ON nt.tag_id = t.id WHERE nt.note_id = ? AND nt.is_inline = 0",
                                (r["id"],),
                            ).fetchall()
                        ]
                    }
                    for r in conn.execute("SELECT * FROM notes ORDER BY id").fetchall()
                ],
                "templates": [dict(r) for r in conn.execute("SELECT * FROM templates WHERE is_builtin = 0 ORDER BY id").fetchall()],
                "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE source = 'standalone' ORDER BY id").fetchall()],
                "bookmarks": [dict(r) for r in conn.execute("SELECT * FROM bookmarks ORDER BY id").fetchall()],
                "flashcards": [dict(r) for r in conn.execute("SELECT * FROM flashcards ORDER BY id").fetchall()],
                "settings": self.get_settings(),
            }

    def import_json(self, payload: Dict[str, Any], merge: bool = True) -> Dict[str, Any]:
        """Restore/merge a JSON backup exported by export_json()."""
        if not isinstance(payload, dict) or "notes" not in payload:
            raise ValueError("Invalid backup JSON format")
        stats = {"folders": 0, "notes": 0, "tasks": 0, "bookmarks": 0, "flashcards": 0}
        folder_map: Dict[int, int] = {}
        existing_folders = {f["name"].lower(): f["id"] for f in self.list_folders()}
        for f in payload.get("folders", []):
            old_id = f.get("id")
            name = (f.get("name") or "").strip()
            if not name:
                continue
            if merge and name.lower() in existing_folders:
                if old_id is not None:
                    folder_map[int(old_id)] = int(existing_folders[name.lower()])
                continue
            created = self.create_folder(name, None, f.get("color", "#6366f1"), f.get("icon", "folder"))
            if old_id is not None:
                folder_map[int(old_id)] = int(created["id"])
            existing_folders[name.lower()] = created["id"]
            stats["folders"] += 1

        note_map: Dict[int, int] = {}
        for n in payload.get("notes", []):
            if n.get("is_trashed"):
                continue
            old_nid = n.get("id")
            old_fid = n.get("folder_id")
            new_fid = folder_map.get(int(old_fid)) if old_fid is not None and int(old_fid) in folder_map else None
            created = self.create_note({
                "title": n.get("title", "Untitled"),
                "content": n.get("content", ""),
                "folder_id": new_fid,
                "note_type": n.get("note_type", "note"),
                "status": n.get("status", "seedling"),
                "is_pinned": n.get("is_pinned", False),
                "is_favorite": n.get("is_favorite", False),
                "daily_date": n.get("daily_date"),
                "tags": n.get("tags", []),
            })
            if old_nid is not None:
                note_map[int(old_nid)] = int(created["id"])
            stats["notes"] += 1

        for t in payload.get("tasks", []):
            if not t.get("title"):
                continue
            nid = note_map.get(int(t["note_id"])) if t.get("note_id") else None
            self.create_task({
                "title": t["title"],
                "status": t.get("status", "todo"),
                "priority": t.get("priority", "medium"),
                "due_date": t.get("due_date"),
                "note_id": nid,
            })
            stats["tasks"] += 1

        for b in payload.get("bookmarks", []):
            if not b.get("title") or not b.get("url"):
                continue
            nid = note_map.get(int(b["note_id"])) if b.get("note_id") else None
            self.create_bookmark({
                "title": b["title"],
                "url": b["url"],
                "author": b.get("author", ""),
                "excerpt": b.get("excerpt", ""),
                "comment": b.get("comment", ""),
                "status": b.get("status", "inbox"),
                "is_favorite": b.get("is_favorite", False),
                "tags": b.get("tags", ""),
                "note_id": nid,
            })
            stats["bookmarks"] += 1

        for fc in payload.get("flashcards", []):
            if not fc.get("front") or not fc.get("back"):
                continue
            nid = note_map.get(int(fc["note_id"])) if fc.get("note_id") else None
            self.create_flashcard({
                "front": fc["front"],
                "back": fc["back"],
                "deck": fc.get("deck", "General"),
                "due_date": fc.get("due_date"),
                "note_id": nid,
            })
            stats["flashcards"] += 1

        if isinstance(payload.get("settings"), dict):
            self.update_settings(payload["settings"])

        return stats

    def export_markdown_zip(self) -> bytes:
        buf = io.BytesIO()
        with self.connect() as conn:
            folders = {int(r["id"]): r["name"] for r in conn.execute("SELECT id, name FROM folders").fetchall()}
            rows = conn.execute("SELECT * FROM notes WHERE is_trashed = 0 ORDER BY id").fetchall()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                used_paths: set[str] = set()
                for r in rows:
                    tags = [
                        tr["name"]
                        for tr in conn.execute(
                            "SELECT t.name FROM tags t JOIN note_tags nt ON nt.tag_id = t.id WHERE nt.note_id = ?",
                            (r["id"],),
                        ).fetchall()
                    ]
                    folder_name = folders.get(r["folder_id"], "Inbox") if r["folder_id"] is not None else "Inbox"
                    safe_folder = re.sub(r'[<>:"/\\|?*]+', "_", folder_name).strip() or "Inbox"
                    safe_title = re.sub(r'[<>:"/\\|?*]+', "_", r["title"]).strip() or f"note-{r['id']}"
                    path = f"{safe_folder}/{safe_title}.md"
                    n = 2
                    while path.lower() in used_paths:
                        path = f"{safe_folder}/{safe_title} ({n}).md"
                        n += 1
                    used_paths.add(path.lower())
                    frontmatter = [
                        "---",
                        f'title: "{r["title"].replace(chr(34), chr(39))}"',
                        f"type: {r['note_type']}",
                        f"status: {r['status']}",
                        f"tags: [{', '.join(tags)}]",
                        f"created: {r['created_at']}",
                        f"updated: {r['updated_at']}",
                        "---",
                        "",
                    ]
                    zf.writestr(path, "\n".join(frontmatter) + (r["content"] or ""))
        return buf.getvalue()

    def import_markdown_note(self, filename: str, raw_content: str, folder_id: Optional[int] = None) -> Dict[str, Any]:
        title = re.sub(r"\.md$", "", Path(filename).name, flags=re.IGNORECASE).strip() or "Imported Note"
        content = raw_content or ""
        tags: List[str] = []
        note_type = "note"
        status = "seedling"
        if content.startswith("---\n"):
            end = content.find("\n---", 4)
            if end != -1:
                fm = content[4:end]
                content = content[end + 4:].lstrip("\r\n")
                for line in fm.splitlines():
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    k = k.strip().lower()
                    v = v.strip().strip('"').strip("'")
                    if k == "title" and v:
                        title = v
                    elif k == "type" and v in NOTE_TYPES:
                        note_type = v
                    elif k == "status" and v in NOTE_STATUSES:
                        status = v
                    elif k == "tags":
                        inner = v.strip("[]")
                        tags = [t.strip().lstrip("#") for t in inner.split(",") if t.strip()]
        return self.create_note({
            "title": title,
            "content": content,
            "folder_id": folder_id,
            "note_type": note_type,
            "status": status,
            "tags": tags,
        })

    # ------------------------------------------------------------------
    # Rich Starter Seed Data (only inserted when database is empty)
    # ------------------------------------------------------------------

    def seed_sample_data(self, force: bool = False) -> Dict[str, Any]:
        with self.connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM notes").fetchone()["c"]
            if count > 0 and not force:
                return {"seeded": False, "reason": "Database already contains notes"}

        f_start = self.create_folder("Getting Started", None, "#6366f1", "compass")
        f_concepts = self.create_folder("Evergreen Notes", None, "#10b981", "sparkles")
        f_lit = self.create_folder("Literature", None, "#f59e0b", "book-open")
        f_projects = self.create_folder("Projects", None, "#ec4899", "rocket")
        f_journal = self.create_folder("Journal", None, "#0ea5e9", "calendar")

        today = local_today()
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()

        n_welcome = self.create_note({
            "title": "Welcome to Your Second Brain",
            "folder_id": f_start["id"],
            "note_type": "note",
            "status": "evergreen",
            "is_pinned": True,
            "is_favorite": True,
            "tags": ["pkm", "guide"],
            "content": (
                "# Welcome to Your Second Brain\n\n"
                "This Personal Knowledge Management (PKM) vault runs **100% locally** on SQLite with full-text search (FTS5), bi-directional links, spaced repetition, and an interactive knowledge graph.\n\n"
                "> [!TIP] Try These First\n"
                "> - Press `Ctrl+K` anywhere to open the **Command Palette** and jump between notes.\n"
                "> - Type `[[` inside the editor to link notes together like [[Zettelkasten Method]] or [[Spaced Repetition]].\n"
                "> - Switch to the **Graph** view in the sidebar to explore how your ideas connect.\n"
                "> - Check off a task below — it stays synced with your **Tasks** board automatically!\n\n"
                "## Explore Core Concepts\n"
                "- [[Zettelkasten Method]] — Turn fleeting thoughts into durable knowledge.\n"
                "- [[Progressive Summarization]] — Distill reading highlights into insight.\n"
                "- [[Spaced Repetition]] — Retain what matters using the SM-2 algorithm.\n"
                "- [[Building a Second Brain]] — Organize with PARA and creative output in mind.\n"
                "- [[Knowledge Graph Architecture]] — How this app indexes links in SQLite.\n\n"
                "## Quick Onboarding Checklist\n"
                "- [x] Open your PKM vault in the browser\n"
                "- [ ] Open the Graph view and double-click a node\n"
                "- [ ] Create today's Daily Note and jot down one priority\n"
                "- [ ] Review due Flashcards in the Study tab\n\n"
                "#onboarding #second-brain\n"
            ),
        })

        self.create_note({
            "title": "Zettelkasten Method",
            "folder_id": f_concepts["id"],
            "note_type": "evergreen",
            "status": "evergreen",
            "is_favorite": True,
            "tags": ["pkm", "thinking", "zettelkasten"],
            "content": (
                "# Zettelkasten Method\n\n"
                "**Core Idea:** Knowledge compounds when notes are *atomic*, written in your own words, and densely connected to related ideas rather than buried in rigid folders.\n\n"
                "## Three Types of Notes\n"
                "1. **Fleeting notes** — Quick reminders or sparks captured during the day.\n"
                "2. **Literature notes** — Concise summaries and citations from books or articles.\n"
                "3. **Evergreen (permanent) notes** — One clear concept per note, linked into your web of thought.\n\n"
                "## Why Linking Beats Folders\n"
                "Folders force a note into a single box. Real ideas belong to multiple contexts at once. By using `[[wikilinks]]`, every note grows richer through [[Bi-Directional Links]] and becomes discoverable inside the [[Knowledge Graph Architecture]].\n\n"
                "## Connected Ideas\n"
                "- Pairs naturally with [[Progressive Summarization]] when processing reading notes.\n"
                "- Strengthened by [[Spaced Repetition]] for long-term recall.\n"
                "- Featured in [[How to Take Smart Notes]].\n"
                "- See also: [[Atomic Note Principles]] (try clicking this unresolved link to create it!).\n\n"
                "#evergreen #synthesis\n"
            ),
        })

        self.create_note({
            "title": "Spaced Repetition",
            "folder_id": f_concepts["id"],
            "note_type": "evergreen",
            "status": "evergreen",
            "tags": ["learning", "memory"],
            "content": (
                "# Spaced Repetition\n\n"
                "**Core Idea:** Review information *just before* you are about to forget it. Each successful recall expands the interval exponentially.\n\n"
                "## The SM-2 Algorithm\n"
                "This vault includes a built-in SM-2 scheduler in SQLite:\n\n"
                "| Rating | Effect on Interval |\n"
                "| --- | --- |\n"
                "| Again (1) | Reset to 1 day, slightly lower ease factor |\n"
                "| Hard (2) | Grow interval conservatively (×1.2) |\n"
                "| Good (3) | Standard growth (1d → 6d → interval × EF) |\n"
                "| Easy (4) | Accelerated growth (+0.15 ease factor) |\n\n"
                "## Best Practices\n"
                "- Write cards **after** understanding the concept in a [[Zettelkasten Method|permanent note]].\n"
                "- Keep prompts atomic: one question, one crisp answer.\n"
                "- Link each card back to its source note for deep context.\n\n"
                "## Related\n"
                "- [[Active Recall]]\n"
                "- [[Welcome to Your Second Brain]]\n\n"
                "#evergreen #learning\n"
            ),
        })

        self.create_note({
            "title": "Progressive Summarization",
            "folder_id": f_concepts["id"],
            "note_type": "evergreen",
            "status": "growing",
            "tags": ["pkm", "reading"],
            "content": (
                "# Progressive Summarization\n\n"
                "A layered highlighting technique popularized by [[Building a Second Brain]] that makes notes rapidly scannable for your future self.\n\n"
                "## The 5 Layers\n"
                "1. **Captured excerpt** — Raw text saved from a bookmark or book.\n"
                "2. **Bolded passages** — The core sentences that carry the meaning.\n"
                "3. **Highlighted gems** — The single best phrases (`==like this==`) inside bolded sections.\n"
                "4. **Executive summary** — A 2–3 sentence synthesis in your own words.\n"
                "5. **Remix** — Turning the insight into a new essay, project, or [[Zettelkasten Method|evergreen note]].\n\n"
                "> [!NOTE] Golden Rule\n"
                "> Only summarize **on demand** when you actually revisit a note — don't waste energy polishing notes you never reuse.\n"
                "\n#reading #synthesis\n"
            ),
        })

        self.create_note({
            "title": "Building a Second Brain",
            "folder_id": f_lit["id"],
            "note_type": "literature",
            "status": "evergreen",
            "tags": ["book", "pkm", "productivity"],
            "content": (
                "# Building a Second Brain\n\n"
                "- **Author:** Tiago Forte\n"
                "- **Framework:** CODE (Capture, Organize, Distill, Express)\n\n"
                "## Key Takeaways\n"
                "- **Capture** what resonates — not everything.\n"
                "- **Organize** by actionability using **PARA**: *Projects, Areas, Resources, Archives*.\n"
                "- **Distill** progressively using [[Progressive Summarization]].\n"
                "- **Express** frequently: knowledge is meant to be shared and created with, not hoarded.\n\n"
                "## Connections\n"
                "- Complements the bottom-up creativity of the [[Zettelkasten Method]].\n"
                "- Compare with [[How to Take Smart Notes]].\n\n"
                "## Follow-up\n"
                "- [ ] Audit current folders against PARA structure\n"
                "\n#literature #book\n"
            ),
        })

        self.create_note({
            "title": "How to Take Smart Notes",
            "folder_id": f_lit["id"],
            "note_type": "literature",
            "status": "growing",
            "tags": ["book", "writing", "zettelkasten"],
            "content": (
                "# How to Take Smart Notes\n\n"
                "- **Author:** Sönke Ahrens\n"
                "- **Core Subject:** Niklas Luhmann's slip-box ([[Zettelkasten Method]])\n\n"
                "## Quotes That Stuck\n"
                "> \"You have to write anyway. Writing is not what follows research, learning, or studying — it is the medium of all this work.\"\n\n"
                "## Insights\n"
                "- Never start from a blank page: assemble drafts from existing linked notes.\n"
                "- Simple workflows beat elaborate systems that create friction.\n"
                "- See also: [[Building a Second Brain]] and [[Spaced Repetition]].\n\n"
                "#literature #writing\n"
            ),
        })

        self.create_note({
            "title": "Knowledge Graph Architecture",
            "folder_id": f_concepts["id"],
            "note_type": "note",
            "status": "growing",
            "tags": ["sqlite", "engineering", "pkm"],
            "content": (
                "# Knowledge Graph Architecture\n\n"
                "How this PKM web app indexes and searches your notes efficiently using **SQLite**:\n\n"
                "```sql\n"
                "-- Full-text search powered by FTS5 with BM25 ranking\n"
                "SELECT rowid, bm25(notes_fts, 10.0, 2.0, 4.0, 6.0) AS score\n"
                "FROM notes_fts\n"
                "WHERE notes_fts MATCH '\"knowledge\"*'\n"
                "ORDER BY score ASC;\n"
                "```\n\n"
                "## Core Tables\n"
                "- `notes` & `folders` — Hierarchical organization + metadata.\n"
                "- `notes_fts` — SQLite FTS5 virtual table for sub-millisecond search.\n"
                "- `note_links` — Directed edges parsed automatically from `[[wikilinks]]`.\n"
                "- `tags` & `note_tags` — Both explicit and inline `#hashtags`.\n"
                "- `note_versions` — Automatic history snapshots.\n"
                "- `tasks`, `bookmarks`, `flashcards`, `review_logs` — Complete PKM workflow.\n\n"
                "## Connected Notes\n"
                "- [[Welcome to Your Second Brain]]\n"
                "- [[Zettelkasten Method]]\n"
                "- [[Q1 Personal Website Redesign]]\n\n"
                "#sqlite #architecture\n"
            ),
        })

        n_project = self.create_note({
            "title": "Q1 Personal Website Redesign",
            "folder_id": f_projects["id"],
            "note_type": "project",
            "status": "growing",
            "is_pinned": True,
            "tags": ["project", "web"],
            "content": (
                "# Q1 Personal Website Redesign\n\n"
                "> [!IMPORTANT] Goal\n"
                "> Publish a fast, writing-focused digital garden powered by notes drafted inside this vault.\n\n"
                "## Milestones\n"
                f"- [x] Choose static architecture & visual tokens @{yesterday}\n"
                f"- [ ] Draft \"Now\" page and 3 flagship essays @{today}\n"
                f"- [ ] Build interactive digital garden note index !high @{(dt.date.today() + dt.timedelta(days=5)).isoformat()}\n"
                f"- [ ] Add RSS feed and light/dark theme toggle @{(dt.date.today() + dt.timedelta(days=10)).isoformat()}\n\n"
                "## References\n"
                "- [[Knowledge Graph Architecture]]\n"
                "- [[Building a Second Brain]]\n"
                "- [[Zettelkasten Method]]\n\n"
                "#project #digital-garden\n"
            ),
        })

        self.create_note({
            "title": today,
            "folder_id": f_journal["id"],
            "note_type": "journal",
            "status": "growing",
            "daily_date": today,
            "tags": ["daily"],
            "content": (
                f"# {today}\n\n"
                "> [!NOTE] Daily Focus\n"
                "> Connect ideas intentionally and finish one meaningful creative output.\n\n"
                "## Top Priorities\n"
                f"- [ ] Organize top 3 notes in [[Welcome to Your Second Brain]] @{today}\n"
                f"- [ ] Advance [[Q1 Personal Website Redesign]] outline @{today}\n"
                "- [ ] Review due flashcards\n\n"
                "## Log\n"
                "- **Morning** — Set up the SQLite PKM vault and imported starter notes.\n\n"
                "## Ideas Captured\n"
                "- Explore combining [[Zettelkasten Method]] with weekly reviews for steady compounding.\n"
                "\n#daily #journal\n"
            ),
        })

        self.create_note({
            "title": "Design Principles for Calm Software",
            "folder_id": f_concepts["id"],
            "note_type": "fleeting",
            "status": "seedling",
            "tags": ["design", "ux"],
            "content": (
                "# Design Principles for Calm Software\n\n"
                "Software for thinking should feel quiet, predictable, and fast:\n"
                "- Instant feedback (< 50ms search and switching)\n"
                "- Generous whitespace and clear visual hierarchy\n"
                "- Keyboard-first navigation (`Ctrl+K`, quick capture)\n"
                "- Local data ownership (plain Markdown & open SQLite database)\n\n"
                "#design #fleeting\n"
            ),
        })

        # Standalone tasks
        self.create_task({
            "title": "Export first JSON backup of the PKM vault",
            "status": "todo",
            "priority": "medium",
            "due_date": (dt.date.today() + dt.timedelta(days=2)).isoformat(),
        })
        self.create_task({
            "title": "Synthesize 2 literature notes into evergreen notes",
            "status": "in_progress",
            "priority": "high",
            "due_date": today,
            "note_id": n_project["id"],
        })
        self.create_task({
            "title": "Read chapter 4 of How to Take Smart Notes",
            "status": "todo",
            "priority": "low",
            "due_date": (dt.date.today() + dt.timedelta(days=4)).isoformat(),
        })

        # Sample bookmarks
        self.create_bookmark({
            "title": "SQLite FTS5 Extension Documentation",
            "url": "https://www.sqlite.org/fts5.html",
            "author": "SQLite Consortium",
            "excerpt": "FTS5 is an SQLite virtual table module that provides full-text search functionality to database applications.",
            "comment": "Great reference for BM25 weights and custom tokenizers.",
            "status": "reading",
            "is_favorite": True,
            "tags": "sqlite, search, docs",
        })
        self.create_bookmark({
            "title": "Evergreen Notes Should Be Atomic",
            "url": "https://notes.andymatuschak.org/Evergreen_notes",
            "author": "Andy Matuschak",
            "excerpt": "Evergreen notes are written and organized to evolve, contribute, and accumulate across projects, across years.",
            "comment": "Essential reading on concept-oriented note-taking.",
            "status": "inbox",
            "tags": "pkm, evergreen, thinking",
        })
        self.create_bookmark({
            "title": "The PARA Method: Universal Organization",
            "url": "https://fortelabs.com/blog/para/",
            "author": "Tiago Forte",
            "excerpt": "Projects, Areas, Resources, Archives — four categories that encompass all information in your life.",
            "status": "read",
            "tags": "productivity, organization",
        })

        # Sample flashcards (due today so Study view is immediately engaging!)
        self.create_flashcard({
            "deck": "PKM Fundamentals",
            "front": "What are the 3 core note types in the Zettelkasten method?",
            "back": "Fleeting notes, Literature notes, and Evergreen (permanent) notes.",
            "note_id": n_welcome["id"],
            "due_date": today,
        })
        self.create_flashcard({
            "deck": "PKM Fundamentals",
            "front": "What does the CODE acronym stand for in Building a Second Brain?",
            "back": "Capture, Organize, Distill, Express.",
            "due_date": today,
        })
        self.create_flashcard({
            "deck": "PKM Fundamentals",
            "front": "What are the four categories of the PARA method?",
            "back": "Projects, Areas, Resources, and Archives.",
            "due_date": today,
        })
        self.create_flashcard({
            "deck": "SQLite & Search",
            "front": "Which SQLite virtual table enables fast BM25 full-text search?",
            "back": "FTS5 (`CREATE VIRTUAL TABLE ... USING fts5(...)`).",
            "due_date": today,
        })
        self.create_flashcard({
            "deck": "PKM Fundamentals",
            "front": "In SM-2 spaced repetition, what happens when you rate a card 'Good' for the first two times?",
            "back": "First review → 1 day interval. Second review → 6 days interval. Subsequent → previous interval × ease factor.",
            "due_date": (dt.date.today() + dt.timedelta(days=1)).isoformat(),
        })

        return {"seeded": True, "notes_created": 10}
