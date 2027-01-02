#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=6,<9"]
# ///
"""Read local Codex, Claude Code, OpenCode, OMP and Cline session metadata. See --help."""

from __future__ import annotations

import argparse
import csv
import errno
import gzip
import json
import math
import ntpath
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import uuid
import zlib
from copy import copy
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path


TOOLS = ("codex", "claude", "opencode", "omp", "cline")
VERSION = "v00.00.14"
BUILD_TIMESTAMP = "2027-01-02T05:22:41Z"
MAX_RECORD_BYTES = 1024 * 1024
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_TITLE_TAIL_BYTES = 1024 * 1024
MAX_METADATA_DEPTH = 32
MAX_WARNINGS = 256

TEXT_FIELDS = frozenset((
    "id", "session_id", "sessionId", "cwd", "directory", "project", "projectPath",
    "originalPath", "workspace_root", "title", "name", "thread_name", "customTitle",
    "summary", "aiTitle", "rollout_path", "fullPath", "messages_path", "prompt",
    "parent_id", "parentID", "parent_session_id",
))


def build_label():
    elapsed = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(BUILD_TIMESTAMP.replace("Z", "+00:00"))).total_seconds()))
    for unit, seconds in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if elapsed >= seconds:
            count = elapsed // seconds
            age = f"{count} {unit}{'s' if count != 1 else ''} ago"
            break
    else:
        age = "just now"
    return f"mwt-sessions {VERSION} | built {BUILD_TIMESTAMP} ({age})"


@dataclass
class Session:
    tool: str
    id: str
    directory: str = ""
    title: str = ""
    updated: float = 0
    archived: bool = False
    subagent: bool = False
    source: str = ""
    origin: str = "Unknown"


def timestamp(value):
    if value is None:
        return 0.0
    try:
        if isinstance(value, (int, float)):
            number = float(value) / 1000 if value > 100_000_000_000 else float(value)
            return number if math.isfinite(number) else 0.0
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return 0.0


def clean(value):
    """Keep metadata and terminal control sequences on a single safe line."""
    return " ".join("".join(c if c.isprintable() else " " for c in str("" if value is None else value)).split())


def origin_label(value):
    """Normalize explicit client/entry-point metadata; never infer from paths."""
    if not isinstance(value, str):
        return "Unknown"
    text = clean(value).casefold()
    if not text or len(text) > 40 or "/" in text or "\\" in text:
        return "Unknown"
    tokens = set("".join(c if c.isalnum() else " " for c in text).split())
    if "sdk" in tokens:
        return "SDK"
    if tokens & {"vscode", "cursor", "windsurf", "jetbrains", "intellij", "ide", "extension", "editor"} or "vs code" in text:
        return "IDE"
    if tokens & {"desktop", "gui"} or text in {"app", "application", "desktop app"}:
        return "Desktop"
    if tokens & {"cli", "tui", "terminal", "shell", "exec"}:
        return "CLI"
    return "Unknown"


def codex_origin(metadata):
    """Prefer an explicit Desktop or CLI originator; both can record their source as vscode."""
    source, originator = (origin_label(metadata.get(field)) for field in ("source", "originator"))
    return originator if originator in ("Desktop", "CLI") or source == "Unknown" else source


def cline_title(value, limit=0):
    """Strip Cline's user-input wrapper and keep a single safe line."""
    text = str(value or "").strip()
    if text.startswith("<user_input") and "</user_input>" in text:
        text = text.partition(">")[2].rpartition("</user_input>")[0]
    text = clean(text)
    return text[:limit] if limit else text


def date(value):
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M") if value else "unknown"
    except (ValueError, OverflowError, OSError):
        return "unknown"


class Store:
    def __init__(self):
        self.sessions: dict[tuple[str, str], Session] = {}
        self.warnings: list[str] = []
        self._warning_messages: set[str] = set()

    def warn(self, message):
        if len(self.warnings) >= MAX_WARNINGS or message in self._warning_messages:
            return
        if len(self.warnings) == MAX_WARNINGS - 1:
            message = "Further metadata warnings suppressed."
        self._warning_messages.add(message)
        self.warnings.append(message)

    def add(self, session):
        if not isinstance(session.id, str) or not session.id or any(
            not isinstance(getattr(session, field), str) or "\0" in getattr(session, field)
            for field in ("id", "directory", "title", "source", "origin")
        ):
            self.warn(f"Skipped invalid {session.tool} session metadata")
            return
        key = (session.tool, session.id)
        old = self.sessions.get(key)
        if old is None:
            self.sessions[key] = session
            return
        # Authoritative database/index metadata is loaded before transcript fallbacks.
        for field in ("directory", "title", "source"):
            if not getattr(old, field):
                setattr(old, field, getattr(session, field))
        if old.origin == "Unknown" and session.origin != "Unknown":
            old.origin = session.origin
        old.updated = max(old.updated, session.updated)
        old.archived |= session.archived
        old.subagent |= session.subagent

    def record(self, obj, path, depth=0):
        """Validate fields without following arbitrarily deep metadata."""
        if depth >= MAX_METADATA_DEPTH:
            self.warn(f"Skipped metadata over nesting limit in {path}")
            return None
        if not isinstance(obj, dict):
            self.warn(f"Skipped non-object metadata in {path}")
            return None
        for field in TEXT_FIELDS & obj.keys():
            value = obj[field]
            if value is not None and (not isinstance(value, str) or "\0" in value):
                self.warn(f"Skipped invalid {field} metadata in {path}")
                return None
        for field in ("payload", "metadata", "time"):
            value = obj.get(field)
            if value is not None and self.record(value, path, depth + 1) is None:
                return None
        if "entries" in obj:
            if not isinstance(obj["entries"], list):
                self.warn(f"Skipped invalid entries metadata in {path}")
                return None
            entries = obj["entries"]
            kept = 0
            for entry in entries:
                if self.record(entry, path, depth + 1) is not None:
                    entries[kept] = entry
                    kept += 1
            del entries[kept:]
        return obj

    def objects(self, path, limit=None):
        if not path.exists():
            return
        try:
            stream = gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb")
            with stream:
                bad, count, consumed = False, 0, 0
                while limit is None or count < limit:
                    remaining = MAX_SCAN_BYTES - consumed
                    if remaining <= 0:
                        break
                    line = stream.readline(min(MAX_RECORD_BYTES, remaining) + 1)
                    if not line:
                        break
                    if len(line) > MAX_RECORD_BYTES or len(line) > remaining:
                        break
                    count += 1
                    consumed += len(line)
                    try:
                        obj = self.record(json.loads(line), path)
                        if obj is not None:
                            yield obj
                    except (ValueError, RecursionError):
                        bad = True
                if bad:
                    self.warn(f"Skipped malformed JSONL records in {path}")
        except (OSError, EOFError, zlib.error) as exc:
            self.warn(f"{path}: {getattr(exc, 'strerror', None) or exc}")

    def latest_titles(self, path):
        """Find Claude's newest titles, which are appended beyond the metadata scan."""
        titles = {}
        try:
            with path.open("rb") as stream:
                start = max(0, stream.seek(0, os.SEEK_END) - MAX_TITLE_TAIL_BYTES)
                stream.seek(start)
                lines = stream.read(MAX_TITLE_TAIL_BYTES).split(b"\n")
        except OSError as exc:
            self.warn(f"{path}: {exc.strerror or exc}")
            return titles
        # Starting partway through the file normally cuts the first record.
        for line in lines[1:] if start else lines:
            if b'"customTitle"' not in line and b'"aiTitle"' not in line:
                continue
            try:
                row = self.record(json.loads(line), path) or {}
            except (ValueError, RecursionError):
                continue  # A live session may be partway through writing a record.
            for field in ("customTitle", "aiTitle"):
                titles[field] = row.get(field) or titles.get(field)
        return titles

    def document(self, path):
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_DOCUMENT_BYTES + 1)
            if len(data) > MAX_DOCUMENT_BYTES:
                self.warn(f"Skipped metadata document over byte limit in {path}")
                return {}
            return self.record(json.loads(data), path) or {}
        except (OSError, ValueError, RecursionError) as exc:
            self.warn(f"Cannot read {path}: {exc}")
            return {}

    def rows(self, path, table, required, fields, *, optional=False):
        """Open SQLite read-only, including WAL data; tolerate optional schema fields."""
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
                conn.row_factory = sqlite3.Row
                columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
                if optional and not columns:
                    return
                if not set(required) <= columns:
                    raise sqlite3.DatabaseError(f"Unsupported {table} schema")
                selected = ", ".join(f'"{field}"' for field in fields if field in columns)
                for row in conn.execute(f'SELECT {selected} FROM "{table}"'):
                    record = self.record(dict(row), path)
                    if record is not None:
                        yield record
        except (sqlite3.Error, OSError) as exc:
            self.warn(f"Cannot read {path}: {exc}")

    def codex(self, root):
        databases = sorted(root.glob("state_*.sqlite"), key=lambda p: int(p.stem.split("_")[-1]) if p.stem.split("_")[-1].isdigit() else -1, reverse=True)
        fields = ("id", "cwd", "title", "name", "updated_at", "updated_at_ms", "archived", "source", "originator", "rollout_path")
        known_paths = set()
        for db in databases:
            for row in self.rows(db, "threads", ("id", "cwd"), fields):
                path = row.get("rollout_path") or ""
                if path:
                    known_paths.add(str(Path(path).resolve()))
                origin = codex_origin(row)
                self.add(Session("codex", row["id"], row.get("cwd") or "", row.get("name") or row.get("title") or "", timestamp(row.get("updated_at_ms") or row.get("updated_at")), bool(row.get("archived")), "subagent" in str(row.get("source", "")).lower(), path or str(db), origin))
        # The index supplies names for older rollouts without database entries.
        titles = {row.get("id"): row for row in self.objects(root / "session_index.jsonl")}
        for folder, archived in (("sessions", False), ("archived_sessions", True)):
            for path in (root / folder).rglob("*.jsonl"):
                if str(path.resolve()) in known_paths:
                    continue
                for row in self.objects(path, 128):
                    if row.get("type") != "session_meta":
                        continue
                    meta = row.get("payload") or {}
                    if not isinstance(meta, dict):
                        continue
                    sid = meta.get("id") or meta.get("session_id") or path.stem
                    index = titles.get(sid, {})
                    origin = codex_origin(meta)
                    self.add(Session("codex", sid, meta.get("cwd") or "", index.get("thread_name") or meta.get("title") or "", max(timestamp(index.get("updated_at")), path.stat().st_mtime), archived, "subagent" in str(meta.get("source", "")).lower(), str(path), origin))
                    break
        for sid, row in titles.items():
            if sid:
                self.add(Session("codex", sid, title=row.get("thread_name") or "", updated=timestamp(row.get("updated_at")), source=str(root / "session_index.jsonl")))

    def claude(self, root):
        # History is useful when a transcript has been removed or moved.
        history = {}
        for row in self.objects(root / "history.jsonl"):
            sid = row.get("sessionId")
            if sid:
                session = history.setdefault(sid, Session("claude", sid, source=str(root / "history.jsonl")))
                session.directory = row.get("project") or session.directory
                session.updated = max(session.updated, timestamp(row.get("timestamp")))
                if session.origin == "Unknown":
                    session.origin = origin_label(row.get("entrypoint"))
        projects = root / "projects"
        for path in projects.glob("*/sessions-index.json"):
            doc = self.document(path)
            for row in doc.get("entries", []):
                if not isinstance(row, dict) or not row.get("sessionId"):
                    continue
                self.add(Session("claude", row["sessionId"], row.get("projectPath") or doc.get("originalPath") or "", row.get("customTitle") or row.get("aiTitle") or row.get("summary") or "", timestamp(row.get("modified") or row.get("created")), False, bool(row.get("isSidechain")), row.get("fullPath") or str(path), origin_label(row.get("entrypoint"))))
        for path in projects.rglob("*.jsonl"):
            # Only transcripts, including nested subagents; tool result files are ignored.
            if path.parent.parent != projects and path.parent.name != "subagents":
                continue
            # The filename is the session ID. Forks and subagents also contain
            # records with their parent's sessionId, which must not replace it.
            sid, directory, origin = path.stem, "", "Unknown"
            custom_title = ai_title = summary = ""
            subagent = path.parent.name == "subagents"
            for row in self.objects(path, 256):
                directory = directory or row.get("cwd") or ""
                custom_title = row.get("customTitle") or custom_title
                ai_title = row.get("aiTitle") or ai_title
                summary = row.get("summary") or summary
                if origin == "Unknown":
                    origin = origin_label(row.get("entrypoint"))
                subagent |= bool(row.get("isSidechain"))
            latest = self.latest_titles(path)
            custom_title = latest.get("customTitle") or custom_title
            ai_title = latest.get("aiTitle") or ai_title
            custom = path.parent / path.stem / "custom-title.json"
            if custom.exists():
                custom_title = self.document(custom).get("customTitle") or custom_title
            title = custom_title or ai_title or summary
            fallback = history.get(sid)
            self.add(Session("claude", sid, directory or (fallback.directory if fallback else ""), title, path.stat().st_mtime, False, subagent, str(path), origin))
            # Generated titles fill gaps; only a chosen title replaces the index's.
            if custom_title and ("claude", sid) in self.sessions:
                self.sessions[("claude", sid)].title = custom_title
        for session in history.values():
            self.add(session)

    def opencode(self, root):
        fields = ("id", "directory", "title", "time_updated", "time_created", "time_archived", "parent_id")
        for db in root.glob("*.db"):
            # Newer OpenCode versions store sessions in session_v2. Read both
            # tables because upgrades may leave records in either one; add()
            # deduplicates overlapping IDs and keeps the richest metadata.
            for table in ("session", "session_v2"):
                for row in self.rows(db, table, ("id", "directory"), fields, optional=True):
                    self.add(Session("opencode", row["id"], row.get("directory") or "", row.get("title") or "", timestamp(row.get("time_updated") or row.get("time_created")), bool(row.get("time_archived")), bool(row.get("parent_id")), str(db)))
        for path in (root / "storage" / "session").rglob("*.json"):
            row = self.document(path)
            if not row:
                continue
            times = row.get("time") or {}
            if not isinstance(times, dict):
                times = {}
            self.add(Session("opencode", row.get("id") or path.stem, row.get("directory") or "", row.get("title") or "", timestamp(times.get("updated") or times.get("created")), bool(times.get("archived")), bool(row.get("parentID")), str(path)))

    def omp(self, root):
        # OMP stores each session as JSONL under a cwd bucket. Subagent
        # transcripts live in the parent's artifacts directory
        # (<session-stem>/<agent>.jsonl); gc moves cold sessions to
        # archive/sessions, gzipping only the top-level transcript.
        for base, archived in ((root / "sessions", False), (root / "archive" / "sessions", True)):
            if not base.is_dir():
                continue
            paths = [*base.rglob("*.jsonl"), *base.rglob("*.jsonl.gz")]
            for path in sorted(paths):
                if path.name.startswith("__advisor"):
                    continue
                try:
                    parts = path.relative_to(base).parts
                except ValueError:
                    continue
                header, title, title_time = None, "", 0.0
                for row in self.objects(path, 64):
                    kind = row.get("type")
                    if kind == "session" and header is None:
                        header = row
                    elif kind == "title":
                        title = row.get("title") or title
                        title_time = timestamp(row.get("updatedAt"))
                    elif kind == "title_change":
                        title = row.get("title") or title
                        title_time = max(title_time, timestamp(row.get("timestamp")))
                    if header is not None and title:
                        break
                if not header or not header.get("id"):
                    continue
                updated = max(timestamp(header.get("timestamp")), title_time)
                # The gzip archive timestamp records the move, not session activity.
                if path.suffix != ".gz":
                    updated = max(updated, path.stat().st_mtime)
                # OMP is a terminal application and records no origin of its own.
                self.add(Session("omp", str(header["id"]), header.get("cwd") or "", title or header.get("title") or "", updated, archived, len(parts) > 2, str(path), "CLI"))

    def cline(self, data, *, isolated=False):
        # Cline keeps authoritative metadata in data/db/sessions.db and mirrors
        # each session to data/sessions/<id>/<id>.json. Sessions resume by ID.
        # The store has no archive flag, so every discovered session is active.
        data = Path(data)
        sessions_root = data / "sessions" if isolated else Path(os.environ.get("CLINE_SESSION_DATA_DIR") or data / "sessions").expanduser()
        database_root = data / "db" if isolated else Path(os.environ.get("CLINE_DB_DATA_DIR") or data / "db").expanduser()
        db = database_root / "sessions.db"
        prompts = {}
        fields = (
            "session_id", "source", "cwd", "workspace_root", "started_at", "updated_at",
            "metadata_json", "prompt", "messages_path", "is_subagent", "parent_session_id",
        )
        for row in (self.rows(db, "sessions", ("session_id",), fields) if db.is_file() else ()):
            metadata = row.get("metadata_json")
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (ValueError, RecursionError):
                    self.warn(f"Skipped invalid Cline metadata in {db}")
                    continue
            if metadata is not None and self.record(metadata, db) is None:
                continue
            metadata = metadata or {}
            if not row.get("session_id"):
                continue
            sid = row["session_id"]
            prompts[sid] = row.get("prompt")
            origin = origin_label(row.get("source"))
            if origin == "Unknown":
                origin = origin_label(metadata.get("source") or metadata.get("origin"))
            self.add(Session(
                "cline", sid,
                row.get("cwd") or row.get("workspace_root") or "",
                cline_title(metadata.get("title")),
                timestamp(row.get("updated_at") or row.get("started_at")),
                False, bool(row.get("is_subagent")) or bool(row.get("parent_session_id")),
                str(row.get("messages_path") or db), origin,
            ))
        # Session files also survive imports and restores without database rows.
        for path in sessions_root.glob("*/*.json"):
            if path.name != path.parent.name + ".json":
                continue
            row = self.document(path)
            if not row:
                continue
            sid = row.get("session_id") or path.parent.name
            metadata = row.get("metadata") or {}
            if not isinstance(metadata, dict):
                metadata = {}
            updated = timestamp(row.get("updated_at") or row.get("ended_at") or row.get("started_at"))
            if not updated and ("cline", sid) not in self.sessions:
                updated = path.stat().st_mtime
            if not prompts.get(sid):
                prompts[sid] = row.get("prompt")
            origin = origin_label(row.get("source") or metadata.get("source") or row.get("origin"))
            self.add(Session(
                "cline", sid,
                row.get("cwd") or row.get("workspace_root") or "",
                cline_title(metadata.get("title")),
                updated,
                False, bool(row.get("is_subagent")) or bool(row.get("parent_session_id")),
                str(path), origin,
            ))
        # The full-text index holds a derived title for older store layouts.
        index = database_root / "session-search.db"
        if index.is_file():
            for row in self.rows(index, "indexed_sessions", ("session_id",), ("session_id", "title")):
                session = self.sessions.get(("cline", str(row.get("session_id"))))
                if session and not session.title and row.get("title"):
                    session.title = clean(row["title"])
        # The prompting message is the last title fallback; keep it to a usable length.
        for sid, prompt in prompts.items():
            session = self.sessions.get(("cline", sid))
            if session and not session.title:
                session.title = cline_title(prompt, 200)


def collect(args):
    store = Store()
    for tool in args.tool or TOOLS:
        try:
            if tool == "cline":
                store.cline(cline_data(args), isolated=bool(args.cline_data_dir))
            else:
                getattr(store, tool)(getattr(args, f"{tool}_home"))
        except OSError as exc:
            store.warn(f"{tool}: {exc}")
    return store


def select(store, args, query="", tool="all", sort="updated", descending=None, status=None):
    sessions = []
    status = status or args.status
    terms = (args.search + " " + query).casefold().split()
    for session in store.sessions.values():
        if tool != "all" and session.tool != tool:
            continue
        if (status == "active" and session.archived) or (status == "archived" and not session.archived):
            continue
        if args.no_subagents and session.subagent:
            continue
        if args.directory and args.directory.casefold() not in session.directory.casefold():
            continue
        haystack = " ".join((session.tool, session.id, session.directory, session.title, session.origin)).casefold()
        if all(term in haystack for term in terms):
            sessions.append(session)
    # Stable secondary order; sort numbers and booleans by their raw values.
    sessions.sort(key=lambda s: (-s.updated, s.tool, s.id))
    def sort_value(session):
        value = getattr(session, sort)
        return value.casefold() if isinstance(value, str) else value
    sessions.sort(key=sort_value, reverse=(sort == "updated" if descending is None else descending))
    return sessions[:args.limit] if args.limit else sessions


def output(sessions, args):
    if args.mode == "json":
        print(json.dumps([asdict(s) for s in sessions], ensure_ascii=False, indent=2))
    elif args.mode == "tsv":
        writer = csv.writer(sys.stdout, delimiter="\t")
        writer.writerow(("tool", "id", "directory", "title", "updated", "archived", "subagent", "source", "origin"))
        for s in sessions:
            writer.writerow((s.tool, s.id, s.directory, s.title, s.updated, s.archived, s.subagent, s.source, s.origin))
    else:
        # Full IDs and directory paths are retained even when stdout is redirected.
        print(f'{"TOOL":8} {"ORIGIN":8} {"UPDATED":16} {"FLAGS":5} {"SESSION ID":36} DIRECTORY / TITLE')
        for s in sessions:
            flags = ("A" if s.archived else "-") + ("S" if s.subagent else "-")
            print(f"{s.tool:8} {s.origin:8} {date(s.updated):16} {flags:5} {clean(s.id):36} {clean(s.directory) or '(unknown)'}")
            if s.title:
                print(f"{'':79} {clean(s.title)[:180]}")
        print(f"\n{len(sessions)} sessions. Flags: A=archived, S=subagent.")


def cline_data(args):
    """Resolve Cline's data directory from its flag or environment variable."""
    if args.cline_data_dir:
        return Path(args.cline_data_dir).expanduser()
    return Path(os.environ.get("CLINE_DATA_DIR") or Path(args.cline_home).expanduser() / "data").expanduser()


def set_claude_config(environment, claude_home):
    """Select a Claude store without signing the user out of the default one.

    Claude Code keeps a separate sign-in for each CLAUDE_CONFIG_DIR value, even
    one naming the default directory. Set it only when the store requires it.
    """
    home = claude_home.expanduser().resolve()
    inherited = environment.get("CLAUDE_CONFIG_DIR")
    if inherited and os.path.isabs(inherited) and Path(inherited).resolve() == home:
        return
    if home == (Path.home() / ".claude").resolve():
        environment.pop("CLAUDE_CONFIG_DIR", None)
    else:
        environment["CLAUDE_CONFIG_DIR"] = str(home)


def installed_app(name):
    """Find a macOS app in the usual folders."""
    for folder in (Path("/Applications"), Path.home() / "Applications"):
        if (folder / name).is_dir():
            return str(folder / name)
    return None


def opencode_desktop_command(session, args):
    """Open a session in the OpenCode app on macOS, or return None if it cannot."""
    if session.tool != "opencode" or session.subagent or sys.platform != "darwin":
        return None
    # The app reads only its own default store.
    if args.opencode_home.expanduser().resolve() != (Path.home() / ".local" / "share" / "opencode").resolve():
        return None
    if not re.fullmatch(r"ses_[A-Za-z0-9]+", session.id):
        return None
    app = installed_app("OpenCode.app")
    return ["/usr/bin/open", "-a", app, f"opencode://session/{session.id}"] if app else None


def codex_desktop_command(session, codex_home):
    """Open a thread in the Codex app on macOS, or return None if it cannot."""
    if session.tool != "codex" or session.subagent or sys.platform != "darwin":
        return None
    # The app reads only its own default store and accepts only UUIDs in links.
    if codex_home != (Path.home() / ".codex").resolve():
        return None
    try:
        thread = uuid.UUID(session.id)
    except ValueError:
        return None
    return ["/usr/bin/open", f"codex://threads/{thread}"] if str(thread) == session.id.lower() else None


def cline_desktop_command(session, args):
    """Open the Cline app on macOS for its own sessions, or return None if it cannot.

    The app offers no link or argument for opening a particular session.
    """
    if session.tool != "cline" or session.origin != "Desktop" or session.subagent or sys.platform != "darwin":
        return None
    # The app shows only its own default store.
    if (cline_data(args).resolve() != (Path.home() / ".cline" / "data").resolve()
            or os.environ.get("CLINE_SESSION_DATA_DIR") or os.environ.get("CLINE_DB_DATA_DIR")):
        return None
    app = installed_app("Cline.app")
    return ["/usr/bin/open", "-a", app] if app else None


def cline_desktop_note(session):
    title = clean(session.title) or session.id
    return f"Cline cannot open a chosen session in its app. Run opens the app; select this session there: {title}"


def launch_targets(session, args):
    """List where a session can open, starting with where it came from."""
    if session.tool == "claude":
        desktop = not session.subagent and (session.origin == "Desktop" or sys.platform == "darwin")
    elif session.tool == "codex":
        desktop = codex_desktop_command(session, args.codex_home.expanduser().resolve())
    elif session.tool == "opencode":
        desktop = opencode_desktop_command(session, args)
    else:
        desktop = cline_desktop_command(session, args)
    if not desktop:
        return ["cli"]
    return ["desktop", "cli"] if session.origin == "Desktop" else ["cli", "desktop"]


def launch_plan(session, args, target):
    """Return what Run executes, what COPY and SAVE keep, its context, and a note."""
    command, directory, environment = prepare_launch(session, args, target)
    app_command = cline_desktop_command(session, args) if target == "desktop" else None
    if app_command:
        return app_command, command, directory, environment, cline_desktop_note(session)
    return command, command, directory, environment, ""


def prepare_launch(session, args, target=None):
    """Validate and build a resume command without a shell; default to the session's origin."""
    targets = launch_targets(session, args)
    target = target or targets[0]
    if target not in targets:
        raise ValueError(f"This {session.tool} session cannot be opened in a desktop app.")
    if not session.directory:
        raise ValueError("This session has no recorded working directory.")
    directory = Path(session.directory).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"Working directory no longer exists: {directory}")
    if session.tool == "codex" and target == "desktop":
        return codex_desktop_command(session, args.codex_home.expanduser().resolve()), directory, os.environ.copy()
    if session.tool == "opencode" and target == "desktop":
        return opencode_desktop_command(session, args), directory, os.environ.copy()
    launcher = "omp2" if session.tool == "omp" else session.tool
    executable = shutil.which(launcher)
    if not executable:
        raise ValueError(f"Cannot find {launcher} on PATH.")
    # Anchor relative PATH entries without resolving symlink-based launchers.
    executable = os.path.abspath(executable)
    if not session.id or session.id.startswith("-"):
        raise ValueError("Invalid session ID.")
    environment = os.environ.copy()
    if session.tool == "codex":
        command = [executable, "resume", session.id, "--cd", str(directory)]
        codex_home = args.codex_home.expanduser().resolve()
        environment["CODEX_HOME"] = str(codex_home)
        config_path = codex_home / "config.toml"
        if config_path.is_file():
            try:
                with config_path.open("rb") as config_file:
                    config = tomllib.load(config_file)
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise ValueError(f"Cannot read Codex configuration {config_path}: {exc}") from exc
            # Resume can inherit the saved thread's provider/model. Pass the configured
            # defaults explicitly so the resumed process uses the current Codex setup.
            model = config.get("model")
            provider = config.get("model_provider")
            if isinstance(model, str) and model:
                command.extend(("--model", model))
            if isinstance(provider, str) and provider:
                command.extend(("--config", f"model_provider={json.dumps(provider)}"))
    elif session.tool == "claude":
        # Nested agent transcripts have file IDs rather than resumable session UUIDs.
        resume = str(Path(session.source).resolve()) if session.subagent and Path(session.source).is_file() else session.id
        command = [executable]
        # Claude Desktop accepts only session IDs, so subagents resume in the terminal.
        if target == "desktop":
            command.append("--desktop")
        command.extend(("--resume", resume))
        set_claude_config(environment, args.claude_home)
    elif session.tool == "opencode":
        command = [executable, "--session", session.id]
        root = args.opencode_home.expanduser().resolve()
        if root.name != "opencode":
            raise ValueError("To resume OpenCode sessions, --opencode-home must end in /opencode (its XDG data folder).")
        environment["XDG_DATA_HOME"] = str(root.parent)
    elif session.tool == "omp":
        # A path also resumes subagent transcripts and archived sessions,
        # where an ID prefix may be ambiguous or not indexed.
        source = Path(session.source).expanduser()
        resume = str(source.resolve()) if session.source and source.is_file() else session.id
        command = [executable, "--resume", resume]
        # An explicit agent dir applies to the default profile; a named profile
        # in the environment would otherwise take precedence over it.
        environment.pop("OMP_PROFILE", None)
        environment.pop("PI_PROFILE", None)
        environment["PI_CODING_AGENT_DIR"] = str(args.omp_home.expanduser().resolve())
    elif session.tool == "cline":
        command = [executable, "--id", session.id, "--tui", "--cwd", str(directory)]
        environment["CLINE_DIR"] = str(args.cline_home.expanduser().resolve())
        environment["CLINE_DATA_DIR"] = str(cline_data(args).resolve())
        if args.cline_data_dir:
            environment["CLINE_SESSION_DATA_DIR"] = str(cline_data(args).resolve() / "sessions")
            environment["CLINE_DB_DATA_DIR"] = str(cline_data(args).resolve() / "db")
    else:
        raise ValueError(f"Unsupported tool: {session.tool}")
    return command, directory, environment


def launch_context(command, directory, environment):
    """Serialize only the tool's launch context, never inherited credentials."""
    # Windows resolves package-manager commands to wrappers such as codex.CMD.
    # Normalize the suffix before selecting the provider-specific environment.
    launcher = ntpath.splitext(ntpath.basename(command[0]))[0].casefold()
    keys = {
        "codex": ("CODEX_HOME",),
        "open": (),
        "claude": ("CLAUDE_CONFIG_DIR",),
        "opencode": ("XDG_DATA_HOME",),
        "omp2": ("PI_CODING_AGENT_DIR",),
        "cline": ("CLINE_DIR", "CLINE_DATA_DIR", "CLINE_SESSION_DATA_DIR", "CLINE_DB_DATA_DIR"),
    }.get(launcher)
    if keys is None:
        raise ValueError(f"Unsupported session launcher: {clean(launcher)}")
    removed = [key for key in keys if key not in environment]
    if launcher == "omp2":
        removed.extend(("OMP_PROFILE", "PI_PROFILE"))
    if sys.platform == "win32":
        def quote(value):
            return "'" + str(value).replace("'", "''") + "'"

        changed = list(dict.fromkeys((*keys, *removed)))
        names = "@(" + ", ".join(quote(key) for key in changed) + ")"
        # A pasted expression must not launch in the wrong folder or leave its
        # provider environment in the caller's PowerShell session.
        setup = ["$mwtLocation = Get-Location", "$mwtEnvironment = @{}",
                 f"foreach ($mwtKey in {names}) {{ $mwtEnvironment[$mwtKey] = [Environment]::GetEnvironmentVariable($mwtKey, 'Process') }}"]
        steps = [f"Set-Location -LiteralPath {quote(directory)} -ErrorAction Stop"]
        steps.extend(f"Remove-Item Env:{key} -ErrorAction SilentlyContinue" for key in removed)
        steps.extend(f"$env:{key} = {quote(environment[key])}" for key in keys if key in environment)
        steps.append("& " + " ".join(quote(value) for value in command))
        restore = f"foreach ($mwtKey in {names}) {{ [Environment]::SetEnvironmentVariable($mwtKey, $mwtEnvironment[$mwtKey], 'Process') }}; Set-Location -LiteralPath $mwtLocation.Path -ErrorAction Stop"
        expression = "& { " + "; ".join(setup) + "; try { " + "; ".join(steps) + " } finally { " + restore + " } }"
        return expression, expression + "\n"

    # Shell built-ins avoid another PATH lookup after entering the project.
    steps = [f"cd {shlex.quote(str(directory))}"]
    if removed:
        steps.append("unset " + " ".join(removed))
    assignments = [f"{key}={environment[key]}" for key in keys if key in environment]
    if assignments:
        steps.append("export " + shlex.join(assignments))
    steps.append("exec " + shlex.join(command))
    expression = "(" + " && ".join(steps) + ")"
    return expression, "#!/bin/sh\n" + expression + "\n"


def save_launch_script(script):
    """Write the platform's script format without assuming Unix file permissions."""
    windows = sys.platform == "win32"
    descriptor, name = tempfile.mkstemp(prefix="mwt-sessions-", suffix=".ps1" if windows else ".sh")
    path = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8-sig" if windows else "utf-8", newline="\n") as stream:
            if not windows:
                os.fchmod(stream.fileno(), 0o700)
            stream.write(script)
    except (OSError, UnicodeError):
        path.unlink(missing_ok=True)
        raise
    return path


def run_resume(command, directory, environment):
    try:
        return subprocess.run(command, cwd=directory, env=environment, check=False)
    except OSError as exc:
        if exc.errno != errno.ENOEXEC:
            raise
        # Local executable shell wrappers may omit a shebang.
        return subprocess.run(["/bin/sh", *command], cwd=directory, env=environment, check=False)


def print_warnings(store):
    """Print metadata warnings safely for terminal display."""
    for warning in store.warnings:
        print(f"Warning: {clean(warning)}", file=sys.stderr)


def run_named_session(store, args):
    name = args.run.strip().casefold()
    if not name:
        print("Session name must not be empty.", file=sys.stderr)
        return 1
    filters = copy(args)
    filters.limit = 0
    candidates = select(store, filters, sort="updated", descending=True)
    folder = name.rstrip("/") or name

    def exact(s):
        directory = s.directory.casefold().rstrip("/")
        return name in (s.id.casefold(), s.title.strip().casefold()) or folder in (directory, directory.rpartition("/")[2])

    def partial(s):
        # A short ID prefix would match too easily to launch an agent with.
        return (name in s.title.casefold() or name in s.directory.casefold().rstrip("/").rpartition("/")[2]
                or (len(name) >= 8 and s.id.casefold().startswith(name)))

    matches = [s for s in candidates if exact(s)] or [s for s in candidates if partial(s)]
    if not matches:
        print(f"No session matching {clean(args.run)!r} within the current filters.", file=sys.stderr)
        return 1
    return launch_session(matches[0], args)


def run_last_session(store, args):
    directory = Path.cwd()
    filters = copy(args)
    filters.limit = 0
    for session in select(store, filters, sort="updated", descending=True):
        if not session.directory:
            continue
        try:
            matches = Path(session.directory).expanduser().resolve() == directory
        except (OSError, RuntimeError, ValueError):
            continue
        if matches:
            return launch_session(session, args)
    print(f"No session for current directory {clean(directory)!r} within the current filters.", file=sys.stderr)
    return 1


def launch_session(session, args):
    try:
        target = launch_targets(session, args)[0] if args.launch == "auto" else args.launch
        command, _, directory, environment, note = launch_plan(session, args, target)
        if note:
            print(note, file=sys.stderr, flush=True)
        else:
            print(f"Resuming {session.tool}: {clean(session.title)} ({clean(session.id)})", file=sys.stderr, flush=True)
        code = run_resume(command, directory, environment).returncode
        return code if code >= 0 else 128 - code
    except (ValueError, OSError) as exc:
        print(f"Cannot resume session: {clean(exc)}", file=sys.stderr)
        return 1


def create_tui_app(store, args):
    """Build the mouse-enabled app; keep Textual imports out of CLI-only use."""
    # Textual 8.x cannot parse Kitty release/repeat events left by child TUIs.
    # Its constants read the environment once, so set this before importing it.
    os.environ.setdefault("TEXTUAL_DISABLE_KITTY_KEY", "1")

    from rich.text import Text
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical
    from textual.message import Message
    from textual.screen import ModalScreen
    from textual.widgets import Button, DataTable, Footer, Input, RadioButton, RadioSet, RichLog, Select, Static

    # Each provider has a distinct accent and a lighter shade for metadata.
    palette = {
        "codex": ("#62d6e8", "#bfdfe7"),
        "claude": ("#eea77e", "#ebd0bf"),
        "opencode": ("#83d6a3", "#c4e4d0"),
        "omp": ("#c9a7f0", "#ded1ee"),
        "cline": ("#8fa9ff", "#d3dcf7"),
    }

    columns = (
        ("tool", "Tool", 9),
        ("origin", "Origin", 10),
        ("updated", "Updated", 18),
        ("directory", "Directory", 48),
        ("title", "Title", 48),
        ("id", "Session ID", 36),
        ("archived", "Archived", 10),
        ("subagent", "Subagent", 10),
        ("source", "Source", 60),
    )

    class LaunchDialog(ModalScreen[str]):
        """Choose Desktop or CLI, show the command, and confirm before running it."""
        CSS = """
        LaunchDialog { align: center middle; }
        #launch-dialog { width: 90%; max-width: 110; height: auto; max-height: 80%; padding: 1 2; border: round $accent; background: $surface; }
        #launch-command { height: auto; max-height: 12; margin: 1 0; padding: 1; border: round $secondary; }
        #launch-target { layout: horizontal; width: auto; height: auto; margin-top: 1; }
        #launch-target RadioButton { width: auto; margin-right: 2; }
        #launch-note { height: auto; margin-top: 1; color: $warning; }
        #launch-buttons { height: 3; align-horizontal: right; }
        #launch-buttons Button { margin-left: 1; }
        """

        BINDINGS = [("escape", "cancel", "Cancel"), ("d", "target('desktop')", "Desktop"), ("c", "target('cli')", "CLI")]

        def __init__(self, plans):
            super().__init__()
            self.plans = plans
            self.choose(next(iter(plans)))

        def choose(self, target):
            self.target = target
            _, command, directory, environment, self.note = self.plans[target]
            self.command, self.script = launch_context(command, directory, environment)
            self.directory = str(directory)

        def compose(self) -> ComposeResult:
            with Vertical(id="launch-dialog"):
                yield Static("Resume this session?", markup=False)
                yield Static(f"Working directory: {self.directory}", markup=False)
                if len(self.plans) > 1:
                    with RadioSet(id="launch-target"):
                        for target in self.plans:
                            yield RadioButton("🖥️  Desktop (d)" if target == "desktop" else "⌨️  CLI (c)",
                                              value=target == self.target, id=f"target-{target}")
                yield Static(id="launch-note", markup=False)
                yield Static(self.command, id="launch-command", markup=False)
                with Horizontal(id="launch-buttons"):
                    yield Button("COPY", id="launch-copy")
                    yield Button("SAVE", id="launch-save")
                    yield Button("Run", variant="primary", id="launch-run")
                    yield Button("Cancel", id="launch-cancel")

        def on_mount(self):
            self.show_plan()
            self.query_one("#launch-run", Button).focus()

        def show_plan(self):
            note = self.query_one("#launch-note", Static)
            note.display = bool(self.note)
            note.update(f"⚠️  {self.note}\n\nCOPY and SAVE keep this terminal command, which resumes the exact session:")
            self.query_one("#launch-command", Static).update(self.command)

        def on_radio_set_changed(self, event: RadioSet.Changed):
            self.choose(event.pressed.id.removeprefix("target-"))
            self.show_plan()

        def action_target(self, target):
            if len(self.plans) > 1 and target in self.plans:
                self.query_one(f"#target-{target}", RadioButton).value = True

        def on_button_pressed(self, event: Button.Pressed):
            event.stop()
            if event.button.id == "launch-copy":
                try:
                    if sys.platform == "darwin":
                        subprocess.run(["pbcopy"], input=self.command, text=True, check=True)
                    else:
                        self.app.copy_to_clipboard(self.command)
                except (OSError, subprocess.CalledProcessError) as exc:
                    self.notify(str(exc), title="Cannot copy command", severity="error")
                else:
                    self.notify("Command copied to clipboard.")
            elif event.button.id == "launch-save":
                try:
                    path = save_launch_script(self.script)
                except (OSError, UnicodeError) as exc:
                    self.notify(str(exc), title="Cannot save command", severity="error")
                else:
                    self.notify(f"Saved {path}", timeout=8)
            elif event.button.id in ("launch-run", "launch-cancel"):
                self.dismiss(self.target if event.button.id == "launch-run" else "")

        def action_cancel(self):
            self.dismiss("")

    class SessionTable(DataTable):
        BINDINGS = [
            Binding("h", "cursor_left", show=False),
            Binding("j", "cursor_down", show=False),
            Binding("k", "cursor_up", show=False),
            Binding("l", "cursor_right", show=False),
            Binding("ctrl+f", "page_down", show=False),
            Binding("ctrl+b", "page_up", show=False),
            Binding("less_than_sign", "scroll_top", show=False),
            Binding("greater_than_sign", "scroll_bottom", show=False),
        ]

        class Launch(Message):
            def __init__(self, key):
                super().__init__()
                self.key = key

        async def _on_click(self, event):
            # Let DataTable handle selection/header sorting once, then distinguish
            # a double-click from its normal single-click RowSelected message.
            event.prevent_default()
            await super()._on_click(event)
            row = event.style.meta.get("row", -1)
            if event.button == 1 and event.chain == 2 and 0 <= row < self.row_count:
                self.post_message(self.Launch(self.ordered_rows[row].key.value))

        def action_select_cursor(self):
            if self.row_count:
                key = self.coordinate_to_cell_key(self.cursor_coordinate).row_key.value
                self.post_message(self.Launch(key))

    class SessionApp(App):
        TITLE = "mwt-sessions"
        CSS = """
        Screen { layout: vertical; }
        #controls { height: 3; }
        #search { width: 1fr; }
        #tool { width: 17; }
        #session-status { width: 15; }
        Button { min-width: 9; }
        #status { height: 1; padding: 0 1; color: $text-muted; }
        #build { height: 1; padding: 0 1; color: $text-muted; }
        #sessions { height: 1fr; border: round $primary; }
        #details { height: 9; border: round $secondary; }
        DataTable > .datatable--header { text-style: bold; }
        DataTable > .datatable--cursor { background: $primary 25%; }
        DataTable > .datatable--hover { background: $primary 15%; }
        """
        BINDINGS = [
            ("ctrl+q", "quit", "Quit"),
            ("q", "quit", "Quit"),
            ("/", "search", "Search"),
            ("escape", "table", "Table"),
            ("r", "reload", "Refresh"),
            ("s", "cycle_sort", "Sort"),
        ]

        def __init__(self):
            super().__init__()
            self.store = store
            self.filters = copy(args)
            self.filters.search = ""  # --search initializes the editable search field.
            self.sort_field = args.sort
            self.descending = args.sort == "updated"
            self.displayed = []
            self.ready = False

        def compose(self) -> ComposeResult:
            with Horizontal(id="controls"):
                yield Input(value=args.search, placeholder="Search tool, origin, directory, title or ID…", id="search")
                yield Select([("All tools", "all"), *((Text(t.title(), style=f"bold {palette[t][0]}"), t) for t in dict.fromkeys(args.tool or TOOLS))], value="all", allow_blank=False, id="tool")
                yield Select([("Active", "active"), ("Archived", "archived"), ("All sessions", "all")], value=args.status, allow_blank=False, id="session-status")
                yield Button("Clear", id="clear")
                yield Button("Refresh", id="refresh")
            yield Static(id="status", markup=False)
            yield Static(build_label(), id="build", markup=False)
            yield SessionTable(id="sessions", cursor_type="row", zebra_stripes=True, fixed_columns=1, cursor_foreground_priority="renderable")
            yield RichLog(id="details", wrap=True, markup=False, highlight=False, min_width=1, auto_scroll=False)
            yield Footer()

        def on_mount(self):
            table = self.query_one("#sessions", DataTable)
            table.border_title = "Sessions · click headers to sort · double-click/Enter to resume"
            self.query_one("#details", RichLog).border_title = "Selected session"
            for key, label, size in columns:
                table.add_column(label, key=key, width=size)
            self.ready = True
            self.rebuild()
            table.focus()

        def rebuild(self):
            if not self.ready:
                return
            table = self.query_one("#sessions", DataTable)
            previous = None
            if table.row_count:
                previous = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            self.displayed = select(
                self.store, self.filters,
                query=self.query_one("#search", Input).value,
                tool=str(self.query_one("#tool", Select).value),
                sort=self.sort_field, descending=self.descending,
                status=str(self.query_one("#session-status", Select).value),
            )
            table.clear()
            restore_row = 0
            for index, session in enumerate(self.displayed):
                key = json.dumps([session.tool, session.id])
                values = [
                    date(session.updated) if field == "updated"
                    else ("Yes" if getattr(session, field) else "No") if field in ("archived", "subagent")
                    else clean(getattr(session, field)) or ("(unknown)" if field == "directory" else "")
                    for field, _, _ in columns
                ]
                accent, lighter = palette[session.tool]
                table.add_row(*(
                    Text(value, style=f"bold {accent}" if field in ("tool", "title") else lighter)
                    for (field, _, _), value in zip(columns, values)
                ), key=key)
                if key == previous:
                    restore_row = index
            for key, label, _ in columns:
                arrow = (" ▼" if self.descending else " ▲") if key == self.sort_field else ""
                table.columns[key].label = Text(label + arrow)
            table.refresh(layout=True)
            direction = "descending" if self.descending else "ascending"
            self.query_one("#status", Static).update(
                f"{len(self.displayed)} sessions · {self.sort_field} {direction} · "
                f"{len(self.store.warnings)} warnings · mouse wheel/scrollbars to scroll"
            )
            if table.row_count:
                table.move_cursor(row=restore_row, column=0)
                self.show_details(json.dumps([self.displayed[restore_row].tool, self.displayed[restore_row].id]))
            else:
                self.show_details(None)

        def show_details(self, key):
            details = self.query_one("#details", RichLog)
            details.clear()
            session = self.store.sessions.get(tuple(json.loads(key))) if key else None
            if session:
                accent, lighter = palette[session.tool]
                for field, value in asdict(session).items():
                    line = Text(f"{field.title()}: ", style=lighter)
                    line.append(date(value) if field == "updated" else clean(value), style=f"bold {accent}" if field in ("tool", "title") else lighter)
                    details.write(line)
            else:
                details.write("No matching sessions. Edit or clear the search to see more.")
            for warning in self.store.warnings:
                details.write(Text("Warning: " + clean(warning)))
            details.scroll_home(animate=False)

        def on_input_changed(self, event: Input.Changed):
            self.rebuild()

        def on_input_submitted(self, event: Input.Submitted):
            self.action_table()

        def on_select_changed(self, event: Select.Changed):
            self.rebuild()

        def on_data_table_header_selected(self, event: DataTable.HeaderSelected):
            field = event.column_key.value
            if self.sort_field == field:
                self.descending = not self.descending
            else:
                self.sort_field, self.descending = field, field == "updated"
            self.rebuild()

        def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted):
            # Ignore queued highlights for rows removed by a search/refresh.
            if event.row_key in event.data_table.rows:
                self.show_details(event.row_key.value)

        def on_data_table_row_selected(self, event: DataTable.RowSelected):
            if event.row_key in event.data_table.rows:
                self.show_details(event.row_key.value)

        def on_session_table_launch(self, event: SessionTable.Launch):
            session = self.store.sessions.get(tuple(json.loads(event.key)))
            if session is None:
                return
            plans, error = {}, None
            for target in launch_targets(session, args):
                try:
                    plans[target] = launch_plan(session, args, target)
                except (ValueError, OSError) as exc:
                    error = error or exc
            if args.launch in plans:
                plans = {args.launch: plans[args.launch], **plans}
            if not plans:
                self.notify(str(error), title="Cannot resume session", severity="error", timeout=8)
                return
            self.push_screen(LaunchDialog(plans), callback=lambda target: self.resume_confirmed(target, session, plans))

        def resume_confirmed(self, target, session, plans):
            if not target:
                return
            command, _, directory, environment, _ = plans[target]
            error, code = "", 0
            # Give the child the current terminal, then return to the browser.
            with self.suspend():
                try:
                    code = run_resume(command, directory, environment).returncode
                except OSError as exc:
                    error = str(exc)
                except KeyboardInterrupt:
                    code = 130
            self.action_reload()
            if error or code:
                self.notify(error or f"{session.tool} exited with status {code}.", title="Resume session", severity="error", timeout=8)

        def on_button_pressed(self, event: Button.Pressed):
            if event.button.id == "clear":
                self.query_one("#search", Input).value = ""
            elif event.button.id == "refresh":
                self.action_reload()

        def action_search(self):
            self.query_one("#search", Input).focus()

        def action_table(self):
            self.query_one("#sessions", DataTable).focus()

        def action_reload(self):
            self.store = collect(args)
            self.rebuild()

        def action_cycle_sort(self):
            fields = [key for key, _, _ in columns]
            self.sort_field = fields[(fields.index(self.sort_field) + 1) % len(fields)]
            self.descending = self.sort_field == "updated"
            self.rebuild()

    return SessionApp()


def tui(store, args):
    create_tui_app(store, args).run()


def parser():
    home = Path.home()
    p = argparse.ArgumentParser(description="List saved local Codex, Claude Code, OpenCode, OMP and Cline sessions and their working directories.", epilog="A name as the first argument implies --run NAME; . implies --last. Examples: ./mwt-sessions.py .; ./mwt-sessions.py 'project name'; ./mwt-sessions.py --tui; ./mwt-sessions.py --tool cline --json")
    p.add_argument("--version", action="version", version=build_label())
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--tui", dest="mode", action="store_const", const="tui", help="interactive terminal browser (default)")
    modes.add_argument("--list", dest="mode", action="store_const", const="list", help="plain text session listing")
    modes.add_argument("--json", dest="mode", action="store_const", const="json", help="JSON array with full metadata")
    modes.add_argument("--tsv", dest="mode", action="store_const", const="tsv", help="tab-separated output")
    modes.add_argument("--run", metavar="SESSION", help="resume the newest session with this title, folder name, or ID, without opening the TUI; exact matches come before partial ones")
    modes.add_argument("--last", action="store_true", help="resume the newest session in the current directory, without opening the TUI")
    p.set_defaults(mode="tui")
    p.add_argument("--launch", choices=("auto", "desktop", "cli"), default="auto", help="open resumed sessions in the desktop app or terminal; auto follows each session's origin, and the TUI lets you change it")
    p.add_argument("--tool", choices=TOOLS, action="append", help="include only this tool (repeatable)")
    p.add_argument("--directory", default="", help="case-insensitive directory substring")
    p.add_argument("--search", default="", help="match all words against tool, ID, directory, title and origin")
    p.add_argument("--sort", choices=("updated", "directory", "tool", "title", "id", "archived", "subagent", "source", "origin"), default="updated")
    p.add_argument("--limit", type=int, default=0, help="maximum displayed sessions; 0 means all")
    statuses = p.add_mutually_exclusive_group()
    statuses.add_argument("--status", choices=("active", "archived", "all"), help="session archive filter (default: active)")
    statuses.add_argument("--archived", dest="status", action="store_const", const="archived", help="show only archived sessions")
    statuses.add_argument("--all", dest="status", action="store_const", const="all", help="show active and archived sessions")
    statuses.add_argument("--exclude-archived", dest="status", action="store_const", const="active", help="show only active sessions (the default)")
    p.set_defaults(status="active")
    subagents = p.add_mutually_exclusive_group()
    subagents.add_argument("--include-subagents", dest="no_subagents", action="store_false", help="include subagent sessions (hidden by default)")
    subagents.add_argument("--no-subagents", dest="no_subagents", action="store_true", help="hide subagent sessions (the default)")
    p.set_defaults(no_subagents=True)
    p.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME") or home / ".codex"))
    p.add_argument("--claude-home", type=Path, default=Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"))
    p.add_argument("--opencode-home", type=Path, default=Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share") / "opencode")
    profile = (os.environ["OMP_PROFILE"] if "OMP_PROFILE" in os.environ else os.environ.get("PI_PROFILE", "")).strip()
    omp_home = Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".omp" / "agent")
    if profile and profile.casefold() != "default":
        # Named profiles ignore PI_CODING_AGENT_DIR and live under their own agent dir.
        omp_home = home / ".omp" / "profiles" / profile / "agent"
        data = os.environ.get("XDG_DATA_HOME")
        if data and (Path(data) / "omp" / "profiles" / profile).is_dir():
            omp_home = Path(data) / "omp" / "profiles" / profile / "agent"
    p.add_argument("--omp-home", type=Path, default=omp_home)
    p.add_argument("--cline-home", type=Path, default=Path(os.environ.get("CLINE_DIR") or home / ".cline"))
    p.add_argument("--cline-data-dir", type=Path, default=None)
    return p


def main(argv=None):
    p = parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == ".":
        argv[0] = "--last"
    elif argv and not argv[0].startswith("-"):
        argv.insert(0, "--run")
    args = p.parse_args(argv)
    if args.limit < 0:
        p.error("--limit must be zero or greater")
    for tool in TOOLS:
        setattr(args, f"{tool}_home", getattr(args, f"{tool}_home").expanduser())
    if args.run is None and not args.last and args.mode == "tui" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        p.error("TUI mode requires an interactive terminal; use --list, --json, or --tsv for noninteractive output")
    store = collect(args)
    if args.run is not None or args.last:
        print_warnings(store)
        return run_last_session(store, args) if args.last else run_named_session(store, args)
    if args.mode == "tui":
        try:
            tui(store, args)
        except Exception as exc:
            # Textual restores terminal settings before reporting errors.
            print(f"TUI failed: {clean(exc)}", file=sys.stderr)
            return 1
    else:
        output(select(store, args, sort=args.sort), args)
    print_warnings(store)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)
    except KeyboardInterrupt:
        raise SystemExit(130)
