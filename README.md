# Synapse PKM — Personal Knowledge Management System (Python & SQLite)

A full-featured, zero-dependency **Personal Knowledge Management (PKM)** web application powered by Python's standard library (`http.server`, `sqlite3`) and a fast, offline-first HTML/CSS/JavaScript SPA with **SQLite FTS5** full-text search.

## Features

- **Notes & Rich Markdown Editor** — Write / Split / Read preview modes, formatting toolbar, Obsidian-style callouts (`> [!NOTE]`), GFM tables, fenced code blocks with copy button, `==highlights==`, word/reading-time counters, autosave, pinning, favorites, archive, and soft-delete Trash.
- **Bi-Directional Links & Unlinked Mentions** — Type `[[Note Title]]` or `[[Title|Alias]]` with live autocomplete. Backlinks (with context snippets), outgoing links, unresolved/wanted links, and unlinked mentions (with 1-click **Link** conversion) are automatically indexed in SQLite.
- **Interactive Knowledge Graph** — Custom HTML5 Canvas force-directed graph with zoom, pan, node dragging, neighbor highlighting, search, folder filter, orphan/unresolved toggles, and a live local mini-graph inside the editor inspector.
- **SQLite FTS5 Full-Text Search & Command Palette (`Ctrl+K`)** — Instant BM25-ranked search with highlighted snippets across notes, plus global search across tasks, bookmarks, flashcards, and tags.
- **Daily Notes & Calendar** — One-click Today's Note (`Alt+D`) generated from the Daily Note template, plus an interactive monthly calendar view.
- **Unified Tasks & Kanban Board** — Automatically extracts `- [ ]` / `- [x]` checkboxes from all notes into SQLite and keeps them two-way synced! Toggle between List and Kanban views (To Do / In Progress / Done).
- **Spaced Repetition Flashcards (SM-2)** — Organize cards by deck, link them to source notes, and run review sessions with Again / Hard / Good / Easy SM-2 scheduling stored in SQLite.
- **Reading Inbox / Bookmarks** — Save URLs, excerpts, and reading status (`inbox`, `reading`, `read`), then convert any bookmark into a structured Literature Note in one click.
- **Version History & Snapshots** — Automatic revision history plus manual snapshots (`Ctrl+S`) with 1-click restore.
- **Templates** — 6 built-in templates (Daily Note, Evergreen Concept, Literature Note, Meeting Notes, Project Brief, Weekly Review) plus custom templates with `{{title}}` and `{{date}}` placeholders.
- **Dashboard & Knowledge Health** — Quick capture bar, KPI cards, 28-day writing activity chart, streak tracking, random rediscovery note, orphan notes, and unresolved links.
- **Backup & Portability** — Export full vault as JSON backup or as a ZIP of `.md` files with YAML frontmatter; import `.md` files or restore JSON backups; rebuild FTS5 index & `VACUUM` database from Settings.

## Running the App

Double-click `run.bat` or run from PowerShell:

```powershell
.\run.bat
```

Or run directly with Python:

```powershell
python3.15 app.py --seed --open
```

Optional CLI flags:

- `--host 127.0.0.1` — Bind address (default: `127.0.0.1`)
- `--port 8080` — Port (default: `8080`)
- `--db pkm.db` — SQLite file path (default: `pkm.db`)
- `--seed` — Load starter notes if the database is empty
- `--open` — Open the app automatically in your default browser

## Keyboard Shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+K` | Command Palette & Global Search |
| `Ctrl+N` | Create New Note |
| `Ctrl+Shift+N` | Quick Capture Modal |
| `Alt+D` | Open Today's Daily Note |
| `Ctrl+S` | Save Note & Record History Snapshot |
| `Ctrl+B` / `Ctrl+I` | Bold / Italic in Editor |
| `Ctrl+\` | Toggle Sidebar |
| `[[` / `#` / `/` | Wikilink, Tag, and Slash-Command Autocomplete |
| `?` | Show Shortcuts |

## SQLite Schema

Stored in `pkm.db` (WAL mode, foreign keys enforced):

- `folders`, `notes`, `notes_fts` (FTS5 virtual table)
- `tags`, `note_tags`, `note_links`, `note_versions`
- `templates`, `tasks`, `bookmarks`, `flashcards`, `review_logs`
- `activity_log`, `settings`

## Deploying to Vercel

This repo is configured for zero-dependency deployment on Vercel:

- Static frontend assets are served from `public/` via Vercel's CDN.
- API routes (`/api/*`) are handled by the Python serverless function at `api/index.py` (wrapping `PKMRequestHandler` from `app.py`).
- Routing and function bundling are configured in `vercel.json`.

### Steps

1. Import the GitHub repository into Vercel (no build command or extra packages required).
2. Deploy with the default settings.
3. Optional: set the `PKM_DB_PATH` environment variable if you want to override the SQLite file path.

### Persistent Storage on Vercel (Turso / Cloud SQLite — Recommended)

Vercel serverless functions have an isolated, ephemeral `/tmp` filesystem. Without a cloud database, creating or editing notes can disappear or return `404` when Vercel routes follow-up requests to a different serverless instance or cold starts.

This app includes a **zero-dependency Turso (libSQL) HTTP adapter** (`turso.py`):

1. Create a free database at [turso.tech](https://turso.tech/) and copy its **Database URL** (`libsql://...`) and **Auth Token**.
2. In your Vercel project → **Settings → Environment Variables**, add:
   - `TURSO_DATABASE_URL` = your Turso database URL
   - `TURSO_AUTH_TOKEN` = your Turso auth token
3. Redeploy on Vercel.

On the first request to an empty Turso database, the app automatically creates the schema and **migrates all data from the bundled `pkm.db`** (folders, notes, tags, links, tasks, bookmarks, flashcards, templates, versions, and settings). You can also run the migration manually:

```powershell
$env:TURSO_DATABASE_URL="libsql://your-db.turso.io"
$env:TURSO_AUTH_TOKEN="your-token"
python3.15 scripts/migrate_to_turso.py
```

Without Turso env vars set, the app falls back to copying `pkm.db` into `/tmp/pkm.db` (single-instance ephemeral mode only). You can verify which backend is active via `GET /api/db/info` (`"backend": "turso"` or `"sqlite"`).

## Running Tests

```powershell
python3.15 -m unittest discover -s tests -v
```
