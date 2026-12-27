"""Fear & Greed: official RSS/Atom headlines, optional local observation archive.
No price prediction, full-text scraping, sentiment scoring or automatic polling.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, date, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

VERSION = '0.1.0'
UTC = timezone.utc
MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class Feed:
    name: str
    url: str
    default_topic: str


FEEDS = (
    Feed('fed_policy', 'https://www.federalreserve.gov/feeds/press_monetary.xml', 'monetary_policy'),
    Feed('fed_speeches', 'https://www.federalreserve.gov/feeds/speeches.xml', 'central_bank_speech'),
    Feed('bls', 'https://www.bls.gov/feed/bls_latest.rss', 'us_economic_statistics'),
    Feed('boj', 'https://www.boj.or.jp/en/rss/whatsnew.xml', 'japan_official_release'),
    Feed('sec', 'https://www.sec.gov/news/pressreleases.rss', 'us_regulation'),
)
TOPICS = {
    'bitcoin': r'\b(?:bitcoin|btc)\b',
    'ethereum': r'\b(?:ethereum|ether|eth)\b',
    'crypto': r'\b(?:crypto\w*|digital assets?|stablecoins?|blockchain|tokeniz\w*)\b',
    'etf': r'\b(?:etfs?|exchange.traded (?:funds?|products?)|etps?)\b',
    'inflation': r'\b(?:inflation|consumer price index|cpi|pce|producer price index|ppi)\b',
    'employment': r'\b(?:employment|unemployment|payrolls?|job openings|labor market)\b',
    'monetary_policy': r'\b(?:fomc|monetary policy|interest rates?|federal funds|policy rates?)\b',
    'financial_stability': r'\b(?:financial stability|bank failure|liquidity|bankruptcy)\b',
}


def utc_now():
    return datetime.now(UTC)


def utc_text(dt):
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError('timezone-aware observation timestamp required')
    return dt.astimezone(UTC).isoformat(timespec='microseconds')


def local_name(tag):
    return tag.rsplit('}', 1)[-1].lower()


def field(element, names):
    for name in names:
        for child in element:
            if local_name(child.tag) == name:
                value = ' '.join(''.join(child.itertext()).split())
                if value:
                    return value
    return None


def date_fields(raw):
    """Never invent a time or timezone for a date-only/ambiguous publication."""
    if not raw:
        return None, None, 'missing'
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
            return None, date.fromisoformat(raw).isoformat(), 'date_only'
        try:
            dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            dt = parsedate_to_datetime(raw)
        if dt is None:
            return None, None, 'unparsed'
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None, dt.date().isoformat(), 'timezone_unknown'
        return utc_text(dt), dt.date().isoformat(), 'timestamp'
    except (ValueError, TypeError, OverflowError):
        return None, None, 'unparsed'


def clean_link(url, base):
    try:
        p = urlsplit(urljoin(base, url))
        if p.scheme not in ('https', 'http') or not p.hostname or p.username or p.password:
            return None
        return urlunsplit((p.scheme, p.netloc, p.path, p.query, ''))
    except ValueError:
        return None


def entry_link(entry, base):
    for child in entry:
        if local_name(child.tag) == 'link' and child.get('rel', 'alternate') == 'alternate':
            link = child.get('href') or child.text
            if link and (valid := clean_link(link.strip(), base)):
                return valid
    return None


def digest(*values):
    return sha256(json.dumps(values, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def parse_feed(body, feed, observed_at):
    if len(body) > MAX_BYTES or re.search(br'<!\s*(DOCTYPE|ENTITY)', body, re.I) or b'\x00' in body:
        raise ValueError('unsupported or unsafe XML')
    root = ET.fromstring(body)
    if local_name(root.tag) not in ('rss', 'rdf', 'feed'):
        raise ValueError('not an RSS/Atom feed')
    if local_name(root.tag) == 'rss' and not any(local_name(e.tag) == 'channel' for e in root):
        raise ValueError('missing RSS channel')
    seen = utc_text(observed_at)
    entries = [e for e in root.iter() if local_name(e.tag) in ('item', 'entry')]
    records, skipped = {}, 0
    for entry in entries:
        title = field(entry, ('title',))
        link = entry_link(entry, feed.url)
        if not title or not link:
            skipped += 1
            continue
        raw = field(entry, ('pubdate', 'published', 'date', 'issued'))
        updated = field(entry, ('updated', 'modified'))
        published, day, precision = date_fields(raw)
        update_utc, _, _ = date_fields(updated)
        flags = []
        if published and published > seen:
            flags.append('publication_after_observation')
        if precision != 'timestamp':
            flags.append('exact_publication_time_unknown')
        topics = sorted({feed.default_topic} | {k for k, pattern in TOPICS.items() if re.search(pattern, title, re.I)})
        item_id = digest(feed.name, link)
        version_id = digest(item_id, title, raw, updated)
        records[version_id] = {'item_id': item_id, 'version_id': version_id, 'source': feed.name,
            'source_type': 'official_release_feed', 'feed_url': feed.url, 'title': title, 'url': link,
            'published_at_utc': published, 'publication_date': day, 'publication_raw': raw,
            'publication_precision': precision, 'updated_at_utc': update_utc, 'updated_raw': updated,
            'observed_at_utc': seen, 'topics': topics, 'flags': flags}
    if entries and not records:
        raise ValueError('feed entries lack usable titles or links')
    return list(records.values()), {'entries': len(entries), 'usable_versions': len(records), 'skipped': skipped}


def fetch_bytes(url, timeout):
    request = Request(url, headers={'User-Agent': 'FearAndGreed research RSS reader/0.1',
        'Accept': 'application/rss+xml, application/atom+xml, application/xml, text/xml, */*'})
    with urlopen(request, timeout=timeout) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError('feed exceeds size limit')
    return body


def collect(timeout=8.0, feeds=FEEDS, fetch=fetch_bytes, clock=utc_now):
    if not 0 < timeout <= 60 or not feeds or len({f.name for f in feeds}) != len(feeds):
        raise ValueError('invalid timeout or feed configuration')
    start = time.monotonic()
    def one(feed):
        body = fetch(feed.url, timeout)
        return parse_feed(body, feed, clock())
    sections, errors, records = {}, {}, []
    with ThreadPoolExecutor(max_workers=min(5, len(feeds))) as pool:
        jobs = {pool.submit(one, f): f.name for f in feeds}
        for future in as_completed(jobs):
            name = jobs[future]
            try:
                items, stats = future.result()
                sections[name] = stats
                records.extend(items)
            except Exception as exc:
                errors[name] = f'{type(exc).__name__}: {str(exc)[:200]}'
    records.sort(key=lambda r: (r['published_at_utc'] or '', r['version_id']), reverse=True)
    return {'version': VERSION, 'status': 'complete' if len(sections) == len(feeds) else 'partial' if sections else 'unavailable',
        'available_sections': len(sections), 'requested_sections': len(feeds), 'headline_versions': len(records),
        'elapsed_seconds': round(time.monotonic() - start, 3), 'sections': sections, 'errors': errors,
        'warnings': ['rss_not_complete_history', 'topics_are_keyword_tags_not_sentiment',
            'no_cross_source_event_deduplication_yet', 'check_source_rights_before_public_or_ai_use'],
        'records': records}


def archive_records(path, records):
    """Record versions, not just latest text; repeated fetches do not erase first seen."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS news_versions (
            version_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, source TEXT NOT NULL,
            first_seen_at_utc TEXT NOT NULL, last_seen_at_utc TEXT NOT NULL, payload TEXT NOT NULL)''')
        db.execute('CREATE INDEX IF NOT EXISTS news_seen_idx ON news_versions(first_seen_at_utc)')
        db.execute('CREATE INDEX IF NOT EXISTS news_item_idx ON news_versions(item_id)')
        before = db.execute('SELECT count(*) FROM news_versions').fetchone()[0]
        for record in records:
            seen = record['observed_at_utc']
            db.execute('''INSERT INTO news_versions VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(version_id) DO UPDATE SET
                first_seen_at_utc=min(first_seen_at_utc,excluded.first_seen_at_utc),
                last_seen_at_utc=max(last_seen_at_utc,excluded.last_seen_at_utc),
                payload=CASE WHEN excluded.last_seen_at_utc >= last_seen_at_utc THEN excluded.payload ELSE payload END''',
                (record['version_id'], record['item_id'], record['source'], seen, seen,
                 json.dumps(record, ensure_ascii=False, allow_nan=False)))
        total = db.execute('SELECT count(*) FROM news_versions').fetchone()[0]
    return {'database': str(path), 'new_versions': total - before, 'total_versions': total}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timeout', type=float, default=8)
    parser.add_argument('--db', type=Path, help='optional SQLite archive path')
    parser.add_argument('--summary', action='store_true')
    args = parser.parse_args()
    try:
        result = collect(args.timeout)
    except ValueError as exc:
        parser.error(str(exc))
    if args.db is not None:
        try:
            result['archive'] = archive_records(args.db, result['records'])
        except (sqlite3.Error, OSError) as exc:
            result['archive_error'] = f'{type(exc).__name__}: {exc}'
    if args.summary:
        result.pop('records')
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result['available_sections'] and 'archive_error' not in result else 1


if __name__ == '__main__':
    sys.exit(main())
