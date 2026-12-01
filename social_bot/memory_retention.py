"""Space recovery for shared memory, preserving the original text and its source."""
from __future__ import annotations

import re
import sqlite3
import time
import zlib

from .memory import WEIGHTS, has_time_reference, is_stable_feature, is_user_question
from .memory_vectors import searchable_content


GIB = 1024 ** 3
DEFAULT_MAX_GIB = 50
MAX_SQLITE_GIB = 262144  # SQLite's maximum page count with 64 KiB pages.
TRANSIENT, ORDINARY, FEATURE = 0, 1, 2
BATCH_SIZE = 96
_TRIVIAL = re.compile(r'(?:你好|您好|谢谢|收到|好的|好|嗯+|哈哈+|晚安|再见|hi|hello|ok)[！!？?。.\s~～]*', re.I)
_TIMELESS_FACT = re.compile(
    r'默认(?:使用|采用|保留|保存|存放|路径|目录)|固定(?:流程|路径|规则|采用)|'
    r'(?:项目代号|流程约定|术语定义)(?:是|为|[：:])')


def init_retention_schema(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in db.execute('PRAGMA table_info(agent_events)')}
        for column, declaration in (
            ('retention', 'INTEGER'),
            ('observations', 'INTEGER NOT NULL DEFAULT 1'),
            ('archive_checked', 'INTEGER NOT NULL DEFAULT 0'),
        ):
            if column not in columns:
                db.execute(f'ALTER TABLE agent_events ADD COLUMN {column} {declaration}')
        db.execute('''CREATE TABLE IF NOT EXISTS agent_pruned(
            event_key TEXT PRIMARY KEY) WITHOUT ROWID''')
        db.execute('''CREATE TABLE IF NOT EXISTS agent_storage(
            key TEXT PRIMARY KEY, value INTEGER NOT NULL) WITHOUT ROWID''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_agent_events_fingerprint ON agent_events(fingerprint)')
        db.execute('''CREATE INDEX IF NOT EXISTS idx_agent_events_archive ON agent_events(created_at)
            WHERE tier='long' AND archive_checked=0''')
        db.execute('''CREATE INDEX IF NOT EXISTS idx_agent_events_retention
            ON agent_events(retention,tier DESC,importance,created_at) WHERE tier<>'core' ''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS agent_event_cleanup AFTER DELETE ON agent_events BEGIN
            DELETE FROM agent_terms WHERE event_id=OLD.id;
            DELETE FROM agent_deliveries WHERE event_key=OLD.event_key;
        END''')


def is_sqlite_full(exc):
    return getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_FULL


def retention_priority(content, role, channel):
    if not searchable_content(content):
        return TRANSIENT
    if role != 'user':
        return ORDINARY if channel == 'video' else TRANSIENT
    text = content.strip()
    if has_time_reference(text) or is_user_question(text) or _TRIVIAL.fullmatch(text):
        return TRANSIENT
    return FEATURE if is_stable_feature(text) or _TIMELESS_FACT.search(text) else ORDINARY


def original_text(content):
    return zlib.decompress(content).decode('utf-8') if isinstance(content, bytes) else content


def page_usage(db):
    pages = db.execute('PRAGMA page_count').fetchone()[0]
    free = db.execute('PRAGMA freelist_count').fetchone()[0]
    return pages, free


def needs_compaction(db, capacity_pages):
    pages, free = page_usage(db)
    return pages - free >= max(1, capacity_pages * 98 // 100)


def _archive(db, rows, *, promote=False):
    compressed = 0
    for event_id, content in rows:
        stored = content
        if isinstance(content, str):
            raw = content.encode('utf-8')
            packed = zlib.compress(raw)
            if len(packed) < len(raw):
                stored = packed
                compressed += 1
        db.execute('''UPDATE agent_events SET content=?,archive_checked=1,
            tier=CASE WHEN ? THEN 'long' ELSE tier END,
            importance=CASE WHEN ? THEN MAX(importance,.75) ELSE importance END WHERE id=?''',
            (stored, promote, promote, event_id))
    return compressed


def _prune(db, rows):
    # Delete first so the same transaction can reuse the pages for replay markers.
    db.executemany('DELETE FROM agent_events WHERE id=?', [(event_id,) for event_id, _ in rows])
    db.executemany('INSERT OR IGNORE INTO agent_pruned VALUES (?)', [(key,) for _, key in rows])
    return len(rows)


def _consolidate_repetitions(db):
    last_id = db.execute("SELECT value FROM agent_storage WHERE key='sweep_after'").fetchone()
    select = '''SELECT id,retention,content,fingerprint,source_id,source_session,endpoint,role,channel
        FROM agent_events WHERE id>? ORDER BY id LIMIT ?'''
    events = db.execute(select, (last_id[0] if last_id else 0, BATCH_SIZE)).fetchall()
    if not events and last_id:
        events = db.execute(select, (0, BATCH_SIZE)).fetchall()
    if not events:
        return 0, 0, 0
    db.execute("""INSERT INTO agent_storage VALUES ('sweep_after',?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (events[-1][0],))

    groups = {}
    for event_id, priority, content, *group in events:
        if priority is None:
            role, channel = group[-2:]
            priority = retention_priority(original_text(content), role, channel)
            db.execute('UPDATE agent_events SET retention=? WHERE id=?', (priority, event_id))
        groups.setdefault(tuple(group), priority)

    merged = promoted = compressed = 0
    for group, priority in groups.items():
        if merged >= BATCH_SIZE:
            break
        # Keep the newest source row in this exact conversation and author scope.
        copies = db.execute('''SELECT id,event_key,tier,importance,observations,content,retention
            FROM agent_events WHERE fingerprint=? AND source_id=? AND source_session=? AND endpoint=?
            AND role=? AND channel=? ORDER BY source_row DESC,id DESC LIMIT ?''',
            (*group, BATCH_SIZE - merged + 1)).fetchall()
        if len(copies) < 2:
            continue
        keep_id, _, keep_tier, _, _, content, _ = copies[0]
        priority = max([priority, *(row[6] for row in copies if row[6] is not None)])
        repeats = sum(row[4] for row in copies)
        importance = max(row[3] for row in copies)
        tiers = {row[2] for row in copies}
        tier = 'core' if 'core' in tiers else 'long' if 'long' in tiers else 'recent'
        if tier == 'recent' and group[-2] == 'user' and priority != TRANSIENT and repeats >= 3:
            tier = 'long'
        db.execute('UPDATE agent_events SET observations=?,importance=?,tier=?,retention=? WHERE id=?',
                   (repeats, importance, tier, priority, keep_id))
        if tier == 'long' and keep_tier == 'recent':
            promoted += 1
            compressed += _archive(db, [(keep_id, content)])
        merged += _prune(db, [(event_id, key) for event_id, key, *_ in copies[1:]])
    return merged, promoted, compressed


def compact_batch(db, capacity_pages):
    cutoff = time.time() - WEIGHTS['long'][1] * 86400
    long_records = db.execute('''SELECT id,content FROM agent_events WHERE tier='long'
        AND archive_checked=0 AND created_at<=? ORDER BY created_at LIMIT ?''', (cutoff, BATCH_SIZE)).fetchall()
    result = dict(compressed=_archive(db, long_records), promoted=0, merged=0, pruned=0)
    if not needs_compaction(db, capacity_pages):
        return result

    merged, promoted, compressed = _consolidate_repetitions(db)
    result.update(merged=merged, promoted=promoted, compressed=result['compressed'] + compressed)
    recent_features = db.execute('''SELECT id,content FROM agent_events WHERE tier='recent'
        AND tier<>'core' AND role='user' AND retention=? ORDER BY importance,created_at LIMIT ?''',
        (FEATURE, BATCH_SIZE)).fetchall()
    result['promoted'] += len(recent_features)
    result['compressed'] += _archive(db, recent_features, promote=True)
    if needs_compaction(db, capacity_pages):
        disposable = db.execute('''SELECT id,event_key,retention FROM agent_events WHERE tier<>'core' AND retention<?
            ORDER BY retention,tier DESC,importance,created_at LIMIT ?''', (FEATURE, BATCH_SIZE)).fetchall()
        if disposable:
            lowest = disposable[0][2]
            candidates = [(event_id, key) for event_id, key, rank in disposable if rank == lowest]
            for start in range(0, len(candidates), 16):
                if not needs_compaction(db, capacity_pages):
                    break
                result['pruned'] += _prune(db, candidates[start:start + 16])
    return result
