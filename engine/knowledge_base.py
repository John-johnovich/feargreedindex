"""Local author-publication staging archive. No external AI or trading scores."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3

VERSION = "0.1.0"
UTC = timezone.utc
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
STAMP = re.compile(r"^(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2})\s+(?:GMT|UTC)([+-]\d{2}:\d{2})$")
MESSAGE = re.compile(r"message(-?\d+)$")
SOURCE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}$")


def utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def parse_stamp(value):
    match = STAMP.fullmatch(value.strip())
    if not match:
        raise ValueError("Missing or unsupported explicit timezone")
    return datetime.strptime(" ".join(match.groups()), "%d.%m.%Y %H:%M:%S %z").astimezone(UTC).isoformat(timespec="seconds")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def has(self, *classes):
        return set(classes) <= set((self.attrs.get("class") or "").split())

    def walk(self):
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.walk()

    def direct(self, *classes):
        return next((c for c in self.children if isinstance(c, Node) and c.has(*classes)), None)

    def text(self):
        if self.tag in {"script", "style"}:
            return ""
        if self.tag == "br":
            return "\n"
        return "".join(c.text() if isinstance(c, Node) else c for c in self.children)


class ExportParser(HTMLParser):
    """Small tree for Telegram's div-based exports; HTML is never executed."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        n = Node(tag, dict(attrs))
        self.stack[-1].children.append(n)
        if tag not in VOID:
            self.stack.append(n)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_export(raw, expected_title, authors, selected_ids=None):
    parser = ExportParser()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    header = next((n for n in parser.root.walk() if n.has("page_header")), None)
    content = header.direct("content") if header else None
    title_node = content.direct("text", "bold") if content else None
    title = title_node.text().strip() if title_node else ""
    if title != expected_title:
        raise ValueError(f"Unexpected chat title: {title!r}; expected {expected_title!r}")
    history = next((n for n in parser.root.walk() if n.has("history")), None)
    if history is None:
        raise ValueError("Missing Telegram history")
    authors = set(authors)
    if not authors or "" in authors:
        raise ValueError("Explicit author allowlist required")
    counts = Counter()
    records = []
    previous_author = None
    ids = set()
    for message in history.children:
        if not isinstance(message, Node) or not message.has("message"):
            continue
        if message.has("service"):
            previous_author = None
            counts["service"] += 1
            continue
        if not message.has("default"):
            previous_author = None
            counts["unsupported_message"] += 1
            continue
        counts["messages"] += 1
        body = message.direct("body")
        sender = body.direct("from_name") if body else None
        author = sender.text().strip() if sender else (previous_author if message.has("joined") else None)
        previous_author = author or None
        if not author:
            counts["unknown_author"] += 1
            continue
        if author not in authors:
            counts["other_author"] += 1
            continue
        if any(n.has("forwarded") for n in message.walk()):
            counts["forwarded"] += 1
            continue
        match = MESSAGE.fullmatch(message.attrs.get("id") or "")
        date = body.direct("date", "details") if body else None
        try:
            if not match or not date:
                raise ValueError("Missing ID or date")
            stamp = parse_stamp(date.attrs.get("title") or "")
        except ValueError:
            counts["invalid_id_or_time"] += 1
            continue
        message_id = match.group(1)
        if selected_ids is not None and message_id not in selected_ids:
            counts["not_selected_by_owner"] += 1
            continue
        if message_id in ids:
            raise ValueError(f"Duplicate message ID in export: {message_id}")
        ids.add(message_id)
        caption = body.direct("text")
        text = caption.text().strip() if caption else ""
        media = []
        links = []
        # Preserve exact references; never open URLs or local paths from the HTML.
        for child in body.children:
            if not isinstance(child, Node):
                continue
            if child.has("media_wrap"):
                refs = sorted({n.attrs[k] for n in child.walk() for k in ("href", "src")
                               if n.attrs.get(k)})
                media.append({"references": refs, "description": child.text().strip()})
        if caption:
            links = sorted({n.attrs["href"] for n in caption.walk() if n.attrs.get("href")})
        reply = body.direct("reply_to")
        reply_ids = []
        if reply:
            for n in reply.walk():
                if n.tag == "a":
                    m = re.fullmatch(r"#go_to_message(-?\d+)", n.attrs.get("href") or "")
                    if m:
                        reply_ids.append(m.group(1))
        if not text and not media:
            counts["empty"] += 1
            continue
        records.append({"message_id": message_id, "author": author, "published_at": stamp,
                        "original_timestamp": date.attrs["title"], "text": text,
                        "media": media, "links": links, "reply_ids": reply_ids})
        counts["selected"] += 1
        counts["with_text"] += bool(text)
        counts["with_media"] += bool(media)
    return records, dict(counts)


SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kb_sources (source_id TEXT PRIMARY KEY, chat_title TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kb_publications (
    source_id TEXT NOT NULL REFERENCES kb_sources(source_id),
    message_id TEXT NOT NULL, author TEXT NOT NULL, published_at TEXT NOT NULL,
    PRIMARY KEY (source_id, message_id)
);
CREATE TABLE IF NOT EXISTS kb_revisions (
    revision_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, message_id TEXT NOT NULL,
    observed_at TEXT NOT NULL, content_json TEXT NOT NULL, body_text TEXT NOT NULL,
    FOREIGN KEY (source_id,message_id) REFERENCES kb_publications(source_id,message_id)
);
CREATE TABLE IF NOT EXISTS kb_archives (
    archive_sha256 TEXT PRIMARY KEY, file_name TEXT NOT NULL, byte_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_provenance (
    revision_id TEXT NOT NULL REFERENCES kb_revisions(revision_id),
    archive_sha256 TEXT NOT NULL REFERENCES kb_archives(archive_sha256),
    PRIMARY KEY (revision_id,archive_sha256)
);
CREATE INDEX IF NOT EXISTS kb_publication_time ON kb_publications(published_at);
CREATE INDEX IF NOT EXISTS kb_revision_message ON kb_revisions(source_id,message_id);
"""


def connect(path, create=False):
    path = Path(path)
    if not create and not path.is_file():
        raise ValueError("Knowledge database does not exist")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "kb_meta" not in tables:
            raise ValueError("Not a knowledge database; choose a separate SQLite file")
        if "kb_meta" not in tables:
            if not create:
                raise ValueError("Not a knowledge database")
            conn.executescript(SCHEMA)
            conn.execute("INSERT INTO kb_meta VALUES ('schema_version','1')")
            conn.commit()
        version = conn.execute("SELECT value FROM kb_meta WHERE key='schema_version'").fetchone()
        if not version or version[0] != "1":
            raise ValueError("Unsupported knowledge database schema")
        return conn
    except Exception:
        conn.close()
        raise


def import_html(conn, path, source_id, expected_title, authors, selected_ids=None):
    if not SOURCE.fullmatch(source_id):
        raise ValueError("source_id must be stable lowercase ASCII identifier")
    path = Path(path)
    raw = path.read_bytes()
    records, counts = parse_export(raw, expected_title, authors, selected_ids)
    digest = sha256(raw).hexdigest()
    observed = utc_now()
    with conn:
        conn.execute("INSERT OR IGNORE INTO kb_sources VALUES (?,?)", (source_id, expected_title))
        if conn.execute("SELECT chat_title FROM kb_sources WHERE source_id=?", (source_id,)).fetchone()[0] != expected_title:
            raise ValueError("Source ID already bound to a different chat title")
        conn.execute("INSERT OR IGNORE INTO kb_archives VALUES (?,?,?)", (digest, path.name, len(raw)))
        new = repeated = new_messages = 0
        for row in records:
            key = (source_id, row["message_id"])
            old = conn.execute("SELECT author,published_at FROM kb_publications WHERE source_id=? AND message_id=?", key).fetchone()
            if old and tuple(old) != (row["author"], row["published_at"]):
                raise ValueError(f"Publication identity conflict: {key}")
            if not old:
                conn.execute("INSERT INTO kb_publications VALUES (?,?,?,?)", (*key, row["author"], row["published_at"]))
                new_messages += 1
            payload = canonical(row)
            revision = sha256(canonical([source_id, row["message_id"], row["author"], row["published_at"], row["text"], row["media"], row["links"], row["reply_ids"]]).encode()).hexdigest()
            cur = conn.execute("INSERT OR IGNORE INTO kb_revisions VALUES (?,?,?,?,?,?)",
                               (revision, *key, observed, payload, row["text"]))
            new += cur.rowcount
            repeated += 1-cur.rowcount
            conn.execute("INSERT OR IGNORE INTO kb_provenance VALUES (?,?)", (revision, digest))
    return {"file": path.name, "source_id": source_id, "archive_sha256": digest,
            "counts": counts, "new_publications": new_messages,
            "new_revisions": new, "repeated_revisions": repeated,
            "published_from": min((r["published_at"] for r in records), default=None),
            "published_to": max((r["published_at"] for r in records), default=None)}


def summary(conn):
    rows = conn.execute("""
    SELECT s.source_id,s.chat_title,COUNT(DISTINCT p.message_id) AS publications,
           COUNT(r.revision_id) AS revisions,MIN(p.published_at) AS published_from,
           MAX(p.published_at) AS published_to
    FROM kb_sources s LEFT JOIN kb_publications p USING(source_id)
    LEFT JOIN kb_revisions r USING(source_id,message_id) GROUP BY s.source_id ORDER BY s.source_id
    """)
    return {"version": VERSION, "scope": "unreviewed_staging_not_prediction_inputs",
            "sources": [dict(r) for r in rows],
            "archives": conn.execute("SELECT COUNT(*) FROM kb_archives").fetchone()[0]}


def search(conn, query, limit=20, source_id=None):
    """Literal Unicode substring search in staging, not author claims or historical RAG."""
    query = query.strip().casefold()
    if not query or not 1 <= limit <= 200:
        raise ValueError("Nonempty query and limit 1..200 required")
    conn.create_function("casefold", 1, str.casefold, deterministic=True)
    rows = conn.execute("""
        SELECT r.revision_id,r.source_id,r.observed_at,r.content_json FROM kb_revisions r
        JOIN kb_publications p USING(source_id,message_id)
        WHERE instr(casefold(r.body_text),?)>0 AND (? IS NULL OR r.source_id=?)
        ORDER BY p.published_at DESC,r.revision_id LIMIT ?
    """, (query, source_id, source_id, limit))
    results = []
    for r in rows:
        item = json.loads(r["content_json"])
        item.update(revision_id=r["revision_id"], source_id=r["source_id"], observed_at=r["observed_at"],
                    historical_availability="unverified_export_revision")
        results.append(item)
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default="knowledge_base.sqlite3")
    sub = p.add_subparsers(dest="action", required=True)
    imp = sub.add_parser("import-html")
    imp.add_argument("--source", required=True)
    imp.add_argument("--chat-title", required=True)
    imp.add_argument("--author", action="append", required=True)
    imp.add_argument("--mixed-chat", action="store_true", help="Mixed conversation: explicit reviewed message IDs required")
    imp.add_argument("--ids-file", help="JSON array of owner-reviewed Telegram message ID strings")
    imp.add_argument("files", nargs="+")
    sub.add_parser("summary")
    find = sub.add_parser("search")
    find.add_argument("--query", required=True)
    find.add_argument("--source")
    find.add_argument("--limit", type=int, default=20)
    args = p.parse_args()
    try:
        with closing(connect(args.db, create=args.action == "import-html")) as conn:
            if args.action == "import-html":
                if args.mixed_chat and not args.ids_file:
                    raise ValueError("Mixed chat import requires --ids-file of reviewed market publications")
                selected_ids = None
                if args.ids_file:
                    selected = json.loads(Path(args.ids_file).read_text(encoding="utf-8-sig"))
                    if not isinstance(selected,list) or not selected or any(not isinstance(x,str) or not re.fullmatch(r"-?\d+",x) for x in selected):
                        raise ValueError("ids-file must be a nonempty JSON array of message ID strings")
                    selected_ids = set(selected)
                reports = []
                errors = []
                for path in args.files:
                    try:
                        reports.append(import_html(conn, path, args.source, args.chat_title, args.author, selected_ids))
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        errors.append({"file": Path(path).name, "error": str(exc)})
                result = {"imports": reports, "errors": errors, **summary(conn)}
                status = 1 if errors else 0
            elif args.action == "summary":
                result, status = summary(conn), 0
            else:
                result, status = {"results": search(conn,args.query,args.limit,args.source),
                                  "scope": "staging_not_reviewed"}, 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return status
    except (OSError, ValueError, sqlite3.Error) as exc:
        p.exit(1, f"Knowledge archive: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
