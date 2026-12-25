-- state.db, migration 0002: the key that makes the outbox drain idempotent (LLD-cache-v2 3.5).
-- Rows that repeat the key would break the index, so the first of each group is kept.

DELETE FROM review_events WHERE rowid NOT IN
  (SELECT min(rowid) FROM review_events GROUP BY ts, doc_id, to_state);

CREATE UNIQUE INDEX review_events_unique ON review_events(ts, doc_id, to_state);
