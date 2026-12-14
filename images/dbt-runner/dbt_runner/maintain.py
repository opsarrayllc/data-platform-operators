"""Iceberg upkeep for the tables a Transformation writes.

Incremental merges leave many small files and a snapshot per run; on a lane
that runs every minute that is over a thousand snapshots a day. This
compacts the files and drops snapshots and unreferenced files older than the
retention.

A run can take hours, so it has to survive a Trino restart: every table waits
for Trino to be ready, and one that fails on a connection or startup error is
tried again.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, TypeVar

from .config import Config
from .trino_conn import TrinoUnavailable, base_tables, is_transient, query, quote_ident, quote_literal, wait_ready

log = logging.getLogger(__name__)

ATTEMPTS = 3
# A coordinator that is going down can still report itself ready.
RETRY_DELAY = 10.0

T = TypeVar("T")


def with_retry(conf: Config, what: str, fn: Callable[[], T]) -> T:
    """Run fn once Trino is ready, again if it fails on a transient error."""
    for attempt in range(1, ATTEMPTS + 1):
        wait_ready(conf.trino)
        try:
            return fn()
        except Exception as e:
            if attempt == ATTEMPTS or not is_transient(e):
                raise
            log.warning("%s failed (attempt %d of %d), retrying: %s", what, attempt, ATTEMPTS, e)
            time.sleep(RETRY_DELAY)
    raise AssertionError("unreachable")


def statements(catalog: str, ns: str, table: str, file_size_threshold: str, retention: str) -> list[str]:
    t = quote_ident(catalog, ns, table)
    return [
        f"ALTER TABLE {t} EXECUTE optimize(file_size_threshold => {quote_literal(file_size_threshold)})",
        f"ALTER TABLE {t} EXECUTE expire_snapshots(retention_threshold => {quote_literal(retention)})",
        f"ALTER TABLE {t} EXECUTE remove_orphan_files(retention_threshold => {quote_literal(retention)})",
    ]


def maintain(conn, conf: Config) -> int:
    """Returns the number of tables that failed; one failure does not stop
    the rest. Raises TrinoUnavailable when Trino stays down, since the
    remaining tables would only wait for it in turn."""
    catalog = conf.trino.catalog
    tables = with_retry(conf, "listing tables", lambda: base_tables(conn, catalog, conf.maintain_namespaces))
    found = {ns for ns, _ in tables}
    for ns in conf.maintain_namespaces:
        if ns not in found:
            log.warning("namespace %s has no tables (or does not exist, or is not readable)", ns)

    failures = 0
    for ns, table in tables:
        pending = statements(catalog, ns, table, conf.file_size_threshold, conf.snapshot_retention)

        def run() -> None:
            # A retry resumes at the statement that failed.
            while pending:
                query(conn, pending[0])
                pending.pop(0)

        try:
            with_retry(conf, f"maintaining {ns}.{table}", run)
            log.info("maintained %s.%s", ns, table)
        except TrinoUnavailable:
            log.error("giving up at %s.%s", ns, table)
            raise
        except Exception:
            log.exception("maintaining %s.%s failed", ns, table)
            failures += 1
    return failures
