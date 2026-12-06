"""Glue between an adapter and the store: run one poll and commit every batch atomically (events plus cursor)."""

import contextlib
from dataclasses import dataclass


@dataclass
class IngestResult:
    batches: int = 0
    events: int = 0
    inserted: int = 0
    duplicates: int = 0
    reassigned: int = 0
    suppressed: int = 0


def ingest_once(adapter, store, *, force_flush: bool = False) -> IngestResult:
    """One pass over every source. Each batch is stored with its cursor in one transaction, so stopping (or crashing) at
    any point loses nothing and duplicates nothing: the next pass resumes from the last committed cursor. The poll generator
    is closed on the way out, so an error in the store never leaves a file handle behind."""
    result = IngestResult()
    with contextlib.closing(adapter.poll(store.get_cursor, force_flush=force_flush)) as batches:
        for batch in batches:
            stored = store.append(batch.events, batch.cursor)
            result.batches += 1
            result.events += len(batch.events)
            result.inserted += stored.inserted
            result.duplicates += stored.duplicates
            result.reassigned += stored.reassigned
            result.suppressed += stored.suppressed
    return result
