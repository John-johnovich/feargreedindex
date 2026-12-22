"""Append-only candidate annotations of author publications. Never a score source."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from knowledge_base import canonical, connect, utc_now

KINDS = {"prospective_hypothesis", "retrospective_observation", "reported_trade_result",
         "conditional_level", "non_market", "methodology_observation"}
STATUSES = {"candidate", "approved", "rejected"}
FIELDS = {"record_id", "parent_version", "revision_id", "kind", "review_status", "evidence",
          "asset", "pair", "venue", "timeframe", "direction", "condition", "target_price",
          "price_currency", "invalidation", "horizon_hours", "level", "notes"}


def positive_decimal(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(f"{name} must be a positive decimal string, not a float")
    try:
        x = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(name) from exc
    if not x.is_finite() or x <= 0:
        raise ValueError(f"{name} must be positive")
    return x


def time_value(value):
    if not isinstance(value, str):
        raise ValueError("Timestamp must be timezone-aware ISO 8601")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Timestamp must have explicit timezone")
    return result


def validate_level(level, publication_time):
    if not isinstance(level, dict) or set(level) - {"shape", "role", "scale", "prices", "anchors", "formed_at", "method", "reference_price"}:
        raise ValueError("Invalid level fields")
    shape = level.get("shape")
    if shape not in {"horizontal", "zone", "trendline", "unknown"}:
        raise ValueError("Unknown level shape")
    if level.get("role") not in {None, "support", "resistance", "mirror", "unknown"}:
        raise ValueError("Unknown level role")
    if level.get("scale") not in {None, "linear", "log"}:
        raise ValueError("Invalid scale")
    if level.get("reference_price") is not None:
        positive_decimal(level["reference_price"], "reference_price")
    prices = level.get("prices", [])
    anchors = level.get("anchors", [])
    if not isinstance(prices, list) or not isinstance(anchors, list):
        raise ValueError("Prices and anchors must be arrays")
    values = [positive_decimal(x,"level price") for x in prices]
    if shape == "horizontal" and len(prices) != 1:
        raise ValueError("Horizontal level requires one price")
    if shape == "zone" and (len(values) != 2 or values[0] >= values[1]):
        raise ValueError("Zone requires ordered distinct prices")
    if shape in {"trendline","unknown"} and prices:
        raise ValueError("Use explicit time-price anchors for a trendline")
    if shape != "trendline" and anchors:
        raise ValueError("Only a trendline accepts anchors")
    # A draft may preserve an incomplete trendline, but no projection is allowed yet.
    if anchors:
        if len(anchors) != 2 or level.get("scale") not in {"linear","log"}:
            raise ValueError("Trendline coordinates require two anchors and explicit scale")
        times = []
        for a in anchors:
            if not isinstance(a,dict) or set(a) != {"time","price"}:
                raise ValueError("Anchor must have exactly time and price")
            times.append(time_value(a["time"]))
            positive_decimal(a["price"],"anchor price")
        if not times[0] < times[1] <= publication_time:
            raise ValueError("Anchors must be distinct, ordered and no later than publication")
    if level.get("formed_at") is not None:
        if time_value(level["formed_at"]) > publication_time:
            raise ValueError("Formation time is later than publication")
    if level.get("method") is not None and not isinstance(level["method"],str):
        raise ValueError("method must be text")


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS kb_annotations (
        version_id TEXT PRIMARY KEY,
        record_id TEXT NOT NULL,
        parent_version TEXT UNIQUE REFERENCES kb_annotations(version_id),
        revision_id TEXT NOT NULL REFERENCES kb_revisions(revision_id),
        saved_at TEXT NOT NULL, review_status TEXT NOT NULL, payload_json TEXT NOT NULL
    )""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS kb_annotations_root ON kb_annotations(record_id) WHERE parent_version IS NULL")
    conn.commit()


def add(conn, record, allow_review=False):
    if not isinstance(record,dict) or set(record) - FIELDS:
        raise ValueError("Unknown annotation fields")
    required = ("record_id","revision_id","kind","review_status","evidence")
    if any(not isinstance(record.get(k),str) or not record[k].strip() for k in required):
        raise ValueError("Required nonempty text fields: " + ", ".join(required))
    rid = record["record_id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", rid):
        raise ValueError("Invalid record_id")
    kind, status = record["kind"], record["review_status"]
    if kind not in KINDS or status not in STATUSES:
        raise ValueError("Invalid kind or review status")
    if status != "candidate" and not allow_review:
        raise ValueError("Approval or rejection requires explicit --review")
    source = conn.execute("""SELECT r.body_text,p.published_at FROM kb_revisions r
        JOIN kb_publications p USING(source_id,message_id) WHERE r.revision_id=?""",
        (record["revision_id"],)).fetchone()
    if source is None or record["evidence"] not in source["body_text"]:
        raise ValueError("Evidence must be an exact substring of the specified existing revision")
    for name in ("asset","pair","venue","timeframe","condition","invalidation","notes","price_currency"):
        if record.get(name) is not None and (not isinstance(record[name],str) or not record[name].strip()):
            raise ValueError(f"{name} must be nonempty text or null")
    if record.get("direction") not in {None,"long","short"}:
        raise ValueError("Direction must be long, short or null")
    if kind != "prospective_hypothesis" and record.get("direction") is not None:
        raise ValueError("Direction belongs only to prospective hypotheses")
    if record.get("target_price") is not None:
        positive_decimal(record["target_price"],"target_price")
        if not record.get("price_currency"):
            raise ValueError("Price currency required")
    horizon = record.get("horizon_hours")
    if horizon is not None and (type(horizon) is not int or horizon <= 0):
        raise ValueError("horizon_hours must be a positive integer or null")
    if record.get("level") is not None:
        if kind != "conditional_level" or not record.get("price_currency"):
            raise ValueError("Geometry belongs to a conditional level with price currency")
        validate_level(record["level"],time_value(source["published_at"]))
    if kind == "conditional_level" and status == "approved":
        level = record.get("level") or {}
        if level.get("shape") not in {"horizontal","zone","trendline"} or (level.get("shape") == "trendline" and not level.get("anchors")):
            raise ValueError("Approved level needs explicit geometry")
        if not record.get("asset"):
            raise ValueError("Approved level needs asset")
    if kind == "prospective_hypothesis" and status == "approved" and not record.get("asset"):
        raise ValueError("Approved hypothesis needs asset")
    payload = canonical(record)
    version_id = sha256(payload.encode()).hexdigest()
    if conn.execute("SELECT 1 FROM kb_annotations WHERE version_id=?", (version_id,)).fetchone():
        return {"version_id":version_id,"inserted":False}
    parent = record.get("parent_version")
    if parent is not None and not isinstance(parent,str):
        raise ValueError("parent_version must be a version ID or null")
    latest = conn.execute("""SELECT a.version_id,a.revision_id FROM kb_annotations a
      WHERE a.record_id=? AND NOT EXISTS (SELECT 1 FROM kb_annotations b WHERE b.parent_version=a.version_id)""",(rid,)).fetchone()
    if latest:
        if parent != latest["version_id"] or record["revision_id"] != latest["revision_id"]:
            raise ValueError("New annotation must extend current version and keep source revision")
    elif parent is not None:
        raise ValueError("Parent not found for this record")
    conn.execute("INSERT INTO kb_annotations VALUES (?,?,?,?,?,?,?)",
                 (version_id,rid,parent,record["revision_id"],utc_now(),status,payload))
    return {"version_id":version_id,"inserted":True}


def list_records(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kb_annotations'").fetchone():
        return []
    rows = conn.execute("""SELECT a.* FROM kb_annotations a WHERE NOT EXISTS
        (SELECT 1 FROM kb_annotations b WHERE b.parent_version=a.version_id) ORDER BY a.record_id""")
    return [dict(json.loads(r["payload_json"]),version_id=r["version_id"], saved_at=r["saved_at"],
                 historical_use="unverified_export_revision", scoring_allowed=False) for r in rows]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",default="knowledge_base.sqlite3")
    sub = p.add_subparsers(dest="action",required=True)
    imp = sub.add_parser("import-json")
    imp.add_argument("file")
    imp.add_argument("--review",action="store_true",help="Explicit human review of approved/rejected annotations")
    sub.add_parser("list")
    args = p.parse_args()
    try:
        with closing(connect(args.db)) as conn:
            if args.action == "import-json":
                items = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
                if not isinstance(items,list):
                    raise ValueError("Expected JSON array")
                initialize(conn)
                with conn:
                    result = [add(conn,item,args.review) for item in items]
                result = {"processed":len(result),"inserted":sum(x["inserted"] for x in result),"records":result}
            else:
                result = {"records":list_records(conn),"scoring_allowed":False}
        print(json.dumps(result,ensure_ascii=False,indent=2))
    except (OSError,ValueError,sqlite3.Error) as exc:
        p.exit(1,f"Knowledge annotations: {exc}\n")


if __name__ == "__main__":
    main()
