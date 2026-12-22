"""Author-level review queue and geometry registry. Read-only; no scores."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path, PurePosixPath
import re
import sqlite3
from urllib.parse import unquote

from knowledge_records import validate_level, time_value

VERSION = "0.1.0"
UTC = timezone.utc
TERM = re.compile(r"поддержк\w*|сопротивлен\w*|зеркальн\w*|трендов\w*|ретест\w*|"
                  r"условн\w*\s+(?:лини\w*|уров\w*|границ\w*)|треугольник\w*|"
                  r"проб[ои][йяю]\w*|клин\w*|(?:торгов\w*|ценов\w*|границ\w*)\s+канал\w*|консолидац\w*|"
                  r"\b(?:support|resistance|trendline|retest|breakout|triangle|wedge)\b", re.I)
ASSETS = {"BTC":re.compile(r"\b(?:BTC(?:USDT|USD)?|бит[кc]оин\w*|bitcoin)\b",re.I),
          "ETH":re.compile(r"\b(?:ETH(?:USDT|USD)?|эфириум\w*|ethereum|эфир\w*)\b",re.I)}
IMAGE_EXTENSIONS = {".jpg",".jpeg",".png",".webp",".bmp",".gif"}


def open_readonly(path):
    path=Path(path)
    if not path.is_file():
        raise ValueError(f"Missing database: {path}")
    conn=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    return conn


def check_kb(conn):
    version=conn.execute("SELECT value FROM kb_meta WHERE key='schema_version'").fetchone()
    if not version or version[0]!="1":
        raise ValueError("Unsupported knowledge database")


def safe_media_reference(ref, root=None):
    """Check local existence only. No media retrieval, rendering or geolocation."""
    if not isinstance(ref,str):
        raise ValueError("Invalid media reference")
    decoded=unquote(ref)
    path=PurePosixPath(decoded)
    valid=(bool(decoded) and not path.is_absolute() and ".." not in path.parts
           and not any(c in decoded for c in "\\:?#\x00") and path.suffix.lower() in IMAGE_EXTENSIONS)
    result={"reference":ref,"kind":"thumbnail" if path.stem.endswith("_thumb") else "image",
            "status":"not_checked"}
    if not valid:
        result["status"]="not_local_image_reference"
    elif root is not None:
        root=Path(root).resolve()
        candidate=root.joinpath(*path.parts).resolve()
        if not candidate.is_relative_to(root):
            result["status"]="outside_media_root"
        else:
            result["status"]="present" if candidate.is_file() else "missing"
    return result


def media_refs(content, root=None):
    refs=sorted({ref for m in content.get("media",[]) for ref in m.get("references",[])})
    return [safe_media_reference(ref,root) for ref in refs]


def review_queue(conn, media_root=None, asset=None, source=None):
    """All matching revisions preserved: export revision order is not historical edit order."""
    check_kb(conn)
    items=[]
    counts=Counter()
    manifest={}
    for row in conn.execute("""SELECT r.revision_id,r.source_id,r.message_id,r.body_text,
        r.content_json,r.observed_at,p.published_at
        FROM kb_revisions r JOIN kb_publications p USING(source_id,message_id)
        ORDER BY p.published_at,r.source_id,r.message_id,r.revision_id"""):
        if source is not None and row["source_id"]!=source: continue
        counts["revisions_scanned"]+=1
        text=row["body_text"]
        content=json.loads(row["content_json"])
        refs=media_refs(content,media_root)
        found=[sym for sym,pattern in ASSETS.items() if pattern.search(text)]
        evidence=[]
        for line in text.splitlines():
            if TERM.search(line):
                evidence.append(line.strip())
        # Media with no caption may still be a chart; don't infer an asset.
        if not evidence and not (not text.strip() and refs):
            continue
        if asset is not None and asset not in found:
            continue
        counts["queue_entries"]+=1
        counts["text_keyword_matches"]+=bool(evidence)
        counts["media_only_entries"]+=not bool(text.strip())
        counts["entries_with_media_references"]+=bool(refs)
        for r in refs:
            key=(row["source_id"],r["reference"])
            if key not in manifest:
                manifest[key]=dict(r,source_id=row["source_id"],revision_ids=[])
            manifest[key]["revision_ids"].append(row["revision_id"])
        items.append({"source_id":row["source_id"],"message_id":row["message_id"],
                      "revision_id":row["revision_id"],"published_at":row["published_at"],
                      "observed_at":row["observed_at"],"publication_url":content.get("publication_url"),"asset_mentions":found,
                      "evidence_lines":evidence,"media":refs,
                      "status":"needs_human_review","scoring_allowed":False})
    counts["unique_publications_in_queue"]=len({(i["source_id"],i["message_id"]) for i in items})
    counts["unique_media_references"]=len(manifest)
    for entry in manifest.values():
        counts["media_"+entry["status"]]+=1
    return {"version":VERSION,"asset_filter":asset,"source_filter":source,"counts":dict(counts),
            "note":"Keyword mentions are not identified assets, confirmed levels or forecasts; media paths are unverified.",
            "items":items,"media_manifest":list(manifest.values()),"scoring_allowed":False}


def geometry_state(level, published_at):
    if not level or level.get("shape")=="unknown":
        return "unknown_shape"
    validate_level(level,time_value(published_at))
    if level["shape"]=="trendline" and not level.get("anchors"):
        return "missing_anchors"
    return "complete"


def registry(conn, media_root=None):
    check_kb(conn)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kb_annotations'").fetchone():
        return []
    rows=conn.execute("""SELECT a.*,p.published_at,r.content_json,r.source_id,r.message_id,r.observed_at
      FROM kb_annotations a JOIN kb_revisions r ON a.revision_id=r.revision_id
      JOIN kb_publications p USING(source_id,message_id)
      WHERE NOT EXISTS (SELECT 1 FROM kb_annotations b WHERE b.parent_version=a.version_id)
      ORDER BY p.published_at,a.record_id""")
    result=[]
    for row in rows:
        payload=json.loads(row["payload_json"])
        if payload["kind"]!="conditional_level":
            continue
        if payload["review_status"]=="rejected":
            state="rejected"
        else:
            state=geometry_state(payload.get("level"),row["published_at"])
        result.append(dict(payload,version_id=row["version_id"],published_at=row["published_at"],
                           source_id=row["source_id"],message_id=row["message_id"],publication_url=json.loads(row["content_json"]).get("publication_url"),
                           observed_at=row["observed_at"],geometry_state=state,
                           media=media_refs(json.loads(row["content_json"]),media_root),
                           research_allowed=state=="complete" and payload["review_status"]=="approved",
                           historical_availability="unverified_export_revision",scoring_allowed=False))
    return result


def project(entry, when, *, allow_candidate=False):
    """Pure time-price geometry in author units; no automatic extrapolation limit here."""
    t=time_value(when) if isinstance(when,str) else when
    if not isinstance(t,datetime) or t.tzinfo is None or t.utcoffset() is None:
        raise ValueError("Projection requires timezone-aware timestamp")
    published=time_value(entry["published_at"])
    if t<published:
        raise ValueError("No projection before source publication")
    permitted = entry.get("review_status")=="approved" or (allow_candidate is True and entry.get("review_status")=="candidate")
    if not permitted or geometry_state(entry.get("level"),entry["published_at"])!="complete":
        raise ValueError("Geometry must be explicit and reviewed")
    level=entry["level"]
    if level["shape"] in ("horizontal","zone"):
        lo,hi=float(level["prices"][0]),float(level["prices"][-1])
    else:
        a,b=level["anchors"]
        t0,t1=time_value(a["time"]),time_value(b["time"])
        x=(t-t0).total_seconds()/(t1-t0).total_seconds()
        p0,p1=float(a["price"]),float(b["price"])
        value=p0+x*(p1-p0) if level["scale"]=="linear" else math.exp(math.log(p0)+x*(math.log(p1)-math.log(p0)))
        lo=hi=value
    if not all(math.isfinite(x) and x>0 for x in (lo,hi)) or lo>hi:
        raise ValueError("Projection outside positive finite price domain")
    return lo,hi


def save_report(path, report, replace=False):
    # Exclusive creation by default; do not silently overwrite research or input files.
    path=Path(path)
    mode="w" if replace else "x"
    data=json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n"
    with path.open(mode,encoding="utf-8") as file:
        file.write(data)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",default="knowledge_base.sqlite3")
    sub=p.add_subparsers(dest="action",required=True)
    q=sub.add_parser("queue")
    q.add_argument("--asset",choices=("BTC","ETH"))
    q.add_argument("--source",help="Restrict to one source, e.g. fg_ru")
    q.add_argument("--media-root",type=Path)
    q.add_argument("--output",type=Path,default=Path("author_level_queue.json"))
    q.add_argument("--replace",action="store_true")
    r=sub.add_parser("registry")
    r.add_argument("--media-root",type=Path)
    x=sub.add_parser("project")
    x.add_argument("--record-id",required=True)
    x.add_argument("--at",required=True)
    a=p.parse_args()
    try:
        with closing(open_readonly(a.db)) as c:
            if a.action=="queue":
                if a.output.resolve()==Path(a.db).resolve():
                    raise ValueError("Output overlaps database")
                if a.media_root is not None and not a.media_root.is_dir():
                    raise ValueError("Media root must exist")
                report=review_queue(c,a.media_root,a.asset,a.source)
                save_report(a.output,report,a.replace)
                result={"output":str(a.output),"counts":report["counts"],
                        "scoring_allowed":False}
            elif a.action=="registry":
                if a.media_root is not None and not a.media_root.is_dir():
                    raise ValueError("Media root must exist")
                items=registry(c,a.media_root)
                result={"count":len(items),"geometry_states":dict(Counter(i["geometry_state"] for i in items)),
                        "research_ready":sum(i["research_allowed"] for i in items),
                        "items":items,"scoring_allowed":False}
            else:
                item=next((i for i in registry(c) if i["record_id"]==a.record_id),None)
                if item is None: raise ValueError("Unknown level record")
                lo,hi=project(item,a.at)
                result={"record_id":a.record_id,"at":a.at,"lower":lo,"upper":hi,
                        "price_currency":item.get("price_currency"),"scoring_allowed":False}
        print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    except (ValueError,ArithmeticError,KeyError,TypeError,OSError,sqlite3.Error) as exc:
        p.exit(1,f"Author levels: {exc}\n")


if __name__=="__main__":
    main()
