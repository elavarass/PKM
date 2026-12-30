"""Zero-dependency Turso / libSQL HTTP API (Hrana v2 pipeline) client.

Implements a sqlite3-compatible subset (Connection, Cursor, Row) using only
Python's standard library (urllib, json, base64, sqlite3 error classes) so the
app can persist data to Turso on Vercel serverless without extra packages.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import sqlite3
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def normalize_turso_url(raw_url: str) -> str:
    """Convert libsql:// or https:// Turso URL into base HTTP origin URL."""
    url = (raw_url or "").strip().rstrip("/")
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    elif url.startswith("wss://"):
        url = "https://" + url[len("wss://"):]
    elif url.startswith("ws://"):
        url = "http://" + url[len("ws://"):]
    if url.endswith("/v2/pipeline"):
        url = url[: -len("/v2/pipeline")]
    return url.rstrip("/")


def get_turso_config() -> Optional[Tuple[str, str]]:
    """Return (base_http_url, auth_token) when Turso env vars are configured."""
    raw_url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if raw_url and token:
        return normalize_turso_url(raw_url), token
    return None


def is_turso_configured() -> bool:
    return get_turso_config() is not None


def _encode_arg(value: Any) -> Dict[str, Any]:
    """Encode a Python parameter into a Hrana v2 pipeline argument object."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def _decode_cell(cell: Dict[str, Any]) -> Any:
    """Decode a Hrana v2 result cell into a native Python value."""
    ctype = cell.get("type")
    if ctype == "null":
        return None
    if ctype == "integer":
        return int(cell["value"])
    if ctype == "float":
        return float(cell["value"])
    if ctype == "blob":
        return base64.b64decode(cell.get("base64", ""))
    return cell.get("value")


def _raise_sql_error(message: str) -> None:
    lower = message.lower()
    if any(
        needle in lower
        for needle in (
            "unique constraint",
            "foreign key constraint",
            "not null constraint",
            "check constraint",
            "constraint failed",
        )
    ):
        raise sqlite3.IntegrityError(message)
    raise sqlite3.OperationalError(message)


def _is_write_sql(sql: str) -> bool:
    head = (sql or "").lstrip()
    # Skip leading SQL comments
    while head.startswith("--") or head.startswith("/*"):
        if head.startswith("--"):
            nl = head.find("\n")
            head = head[nl + 1 :].lstrip() if nl != -1 else ""
        else:
            end = head.find("*/")
            head = head[end + 2 :].lstrip() if end != -1 else ""
    first = head.split(None, 1)[0].upper() if head else ""
    return first in ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")


def split_sql_statements(script: str) -> List[str]:
    """Split a SQL script on top-level semicolons, respecting quotes and comments."""
    statements: List[str] = []
    buf: List[str] = []
    i = 0
    n = len(script)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append(ch)
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


class TursoRow:
    """Row object compatible with sqlite3.Row (dict(), row['col'], row[0])."""

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        self._columns = list(columns)
        self._values = list(values)
        self._map = {col: val for col, val in zip(self._columns, self._values)}

    def keys(self) -> List[str]:
        return list(self._columns)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)):
            return self._values[key]
        return self._map[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def get(self, key: str, default: Any = None) -> Any:
        return self._map.get(key, default)

    def __repr__(self) -> str:
        return f"TursoRow({self._map!r})"


class TursoCursor:
    """Cursor object compatible with sqlite3.Cursor."""

    def __init__(
        self,
        rows: List[TursoRow],
        columns: List[str],
        lastrowid: Optional[int],
        rowcount: int,
    ) -> None:
        self._rows = rows
        self._idx = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self.description = [(c, None, None, None, None, None, None) for c in columns] if columns else None

    def fetchone(self) -> Optional[TursoRow]:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self) -> List[TursoRow]:
        if self._idx == 0:
            self._idx = len(self._rows)
            return list(self._rows)
        rest = self._rows[self._idx :]
        self._idx = len(self._rows)
        return rest

    def fetchmany(self, size: int = 1) -> List[TursoRow]:
        end = min(self._idx + size, len(self._rows))
        chunk = self._rows[self._idx : end]
        self._idx = end
        return chunk

    def __iter__(self):
        return iter(self.fetchall())


class TursoConnection:
    """sqlite3.Connection-compatible wrapper backed by Turso Hrana v2 HTTP API."""

    is_turso = True

    def __init__(self, base_url: str, auth_token: str, timeout: float = 20.0) -> None:
        self._origin_url = normalize_turso_url(base_url)
        self._stream_base_url: str = self._origin_url
        self._auth_token = auth_token
        self._timeout = timeout
        self._baton: Optional[str] = None
        self._in_tx = False
        self._closed = False
        self._http_conn: Optional[http.client.HTTPConnection] = None
        self._http_key: Optional[Tuple[str, str, int]] = None
        self.row_factory: Any = None

    def _close_http(self) -> None:
        if self._http_conn is not None:
            try:
                self._http_conn.close()
            except Exception:
                pass
            self._http_conn = None
            self._http_key = None

    def _get_http(self, parsed: urllib.parse.SplitResult) -> http.client.HTTPConnection:
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port)
        if self._http_conn is not None and self._http_key == key:
            return self._http_conn
        self._close_http()
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=self._timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self._timeout)
        self._http_conn = conn
        self._http_key = key
        return conn

    def _pipeline(
        self,
        requests: List[Dict[str, Any]],
        *,
        include_baton: bool = True,
        close_after: bool = False,
    ) -> Dict[str, Any]:
        reqs = list(requests)
        if close_after:
            reqs.append({"type": "close"})

        payload: Dict[str, Any] = {"requests": reqs}
        if include_baton and self._baton:
            payload["baton"] = self._baton

        url = f"{self._stream_base_url}/v2/pipeline"
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._auth_token}",
            "Content-Type": "application/json",
            "Content-Length": str(len(data)),
            "Connection": "close" if close_after else "keep-alive",
        }

        status = 0
        raw_body = b""
        for attempt in range(2):
            try:
                conn = self._get_http(parsed)
                conn.request("POST", path, body=data, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                raw_body = resp.read()
                break
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, http.client.CannotSendRequest) as exc:
                self._close_http()
                if attempt == 1:
                    raise sqlite3.OperationalError(f"Turso connection error: {exc}") from exc
            except OSError as exc:
                self._close_http()
                raise sqlite3.OperationalError(f"Turso connection error: {exc}") from exc

        if status >= 400:
            detail = raw_body.decode("utf-8", errors="replace")
            raise sqlite3.OperationalError(f"Turso HTTP {status}: {detail}")

        body = json.loads(raw_body.decode("utf-8"))

        if close_after:
            self._baton = None
            self._stream_base_url = self._origin_url
            self._close_http()
        else:
            new_baton = body.get("baton")
            if new_baton:
                self._baton = new_baton
            new_base = body.get("base_url")
            if new_base:
                self._stream_base_url = normalize_turso_url(new_base)

        return body

    def _parse_execute_result(self, entry: Dict[str, Any]) -> TursoCursor:
        if entry.get("type") == "error":
            err = entry.get("error") or {}
            _raise_sql_error(err.get("message") or str(err))

        resp = entry.get("response") or {}
        if resp.get("type") != "execute":
            return TursoCursor([], [], None, 0)

        result = resp.get("result") or {}
        cols = [c.get("name", "") for c in (result.get("cols") or [])]
        raw_rows = result.get("rows") or []
        rows = [TursoRow(cols, [_decode_cell(cell) for cell in r]) for r in raw_rows]

        last_raw = result.get("last_insert_rowid")
        lastrowid = int(last_raw) if last_raw is not None else None
        rowcount = int(result.get("affected_row_count") or 0)
        return TursoCursor(rows, cols, lastrowid, rowcount)

    def _make_stmt(self, sql: str, params: Sequence[Any] = ()) -> Dict[str, Any]:
        stmt: Dict[str, Any] = {"sql": sql}
        if params:
            stmt["args"] = [_encode_arg(p) for p in params]
        return {"type": "execute", "stmt": stmt}

    def execute(self, sql: str, params: Sequence[Any] = ()) -> TursoCursor:
        stripped = (sql or "").strip()
        upper = stripped.upper()

        # Skip SQLite local file PRAGMAs that aren't needed over HTTP
        if upper.startswith("PRAGMA JOURNAL_MODE") or upper.startswith("PRAGMA SYNCHRONOUS"):
            return TursoCursor([], [], None, 0)

        # Skip explicit VACUUM inside HTTP requests
        if upper == "VACUUM":
            return TursoCursor([], [], None, 0)

        reqs: List[Dict[str, Any]] = []
        started_tx = False
        if not self._in_tx and _is_write_sql(stripped) and not upper.startswith("CREATE VIRTUAL TABLE"):
            reqs.append(self._make_stmt("BEGIN"))
            started_tx = True

        reqs.append(self._make_stmt(stripped, list(params) if params is not None else ()))
        body = self._pipeline(reqs, include_baton=True, close_after=False)
        results = body.get("results") or []

        if started_tx:
            if results and results[0].get("type") == "error":
                err = results[0].get("error") or {}
                _raise_sql_error(err.get("message") or str(err))
            self._in_tx = True
            target = results[1] if len(results) > 1 else {"type": "ok", "response": {}}
        else:
            target = results[0] if results else {"type": "ok", "response": {}}

        return self._parse_execute_result(target)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> TursoCursor:
        pairs = [(sql, list(p)) for p in seq_of_params]
        if not pairs:
            return TursoCursor([], [], None, 0)
        return self.execute_batch(pairs)

    def execute_batch(self, statements: Sequence[Tuple[str, Sequence[Any]]]) -> TursoCursor:
        """Execute many (sql, params) statements in minimal HTTP pipeline round-trips."""
        last_cursor = TursoCursor([], [], None, 0)
        if not statements:
            return last_cursor

        chunk_size = 50
        for start in range(0, len(statements), chunk_size):
            chunk = statements[start : start + chunk_size]
            reqs = [self._make_stmt(sql, params) for sql, params in chunk]
            body = self._pipeline(reqs, include_baton=True, close_after=False)
            results = body.get("results") or []
            for entry in results:
                last_cursor = self._parse_execute_result(entry)
        return last_cursor

    def executescript(self, script: str) -> None:
        stmts = split_sql_statements(script)
        if not stmts:
            return
        self.execute_batch([(s, ()) for s in stmts])

    def commit(self) -> None:
        if self._closed:
            return
        if self._in_tx:
            try:
                self._pipeline([self._make_stmt("COMMIT")], include_baton=True, close_after=True)
            finally:
                self._in_tx = False
        elif self._baton:
            self._pipeline([], include_baton=True, close_after=True)

    def rollback(self) -> None:
        if self._closed:
            return
        if self._in_tx:
            try:
                self._pipeline([self._make_stmt("ROLLBACK")], include_baton=True, close_after=True)
            except Exception:
                self._baton = None
                self._stream_base_url = self._origin_url
            finally:
                self._in_tx = False
        elif self._baton:
            try:
                self._pipeline([], include_baton=True, close_after=True)
            except Exception:
                self._baton = None
                self._stream_base_url = self._origin_url

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._baton:
            try:
                if self._in_tx:
                    self._pipeline([self._make_stmt("ROLLBACK")], include_baton=True, close_after=True)
                else:
                    self._pipeline([], include_baton=True, close_after=True)
            except Exception:
                pass
            finally:
                self._baton = None
                self._in_tx = False
                self._stream_base_url = self._origin_url
        self._close_http()
