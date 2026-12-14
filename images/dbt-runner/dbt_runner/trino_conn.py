"""Trino connections signed in with the pod's projected ServiceAccount token.

The kubelet rotates the token file well before the token expires, and a dbt
run or a long optimize can outlast one token. So the token is read from the
file on every HTTP request instead of once per connection, both for the
runner's own queries and for dbt's (see patch_dbt_trino).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable

import requests
import trino
import trino.auth
import trino.dbapi
import trino.exceptions

from .config import Trino

log = logging.getLogger(__name__)

# How long wait_ready gives a restarting coordinator, and how often it asks.
READY_TIMEOUT = 600.0
READY_INTERVAL = 5.0

# Query errors that mean a node was starting, stopping or gone, rather than
# that something is wrong with the statement.
_TRANSIENT_ERRORS = frozenset({
    "SERVER_STARTING_UP",
    "SERVER_SHUTTING_DOWN",
    "NO_NODES_AVAILABLE",
    "REMOTE_HOST_GONE",
    "TOO_MANY_REQUESTS_FAILED",
    "PAGE_TRANSPORT_ERROR",
    "PAGE_TRANSPORT_TIMEOUT",
})


class _FileBearer(requests.auth.AuthBase):
    def __init__(self, path: str):
        self.path = path

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        with open(self.path) as f:
            r.headers["Authorization"] = "Bearer " + f.read().strip()
        return r


class FileJWTAuthentication(trino.auth.Authentication):
    def __init__(self, path: str):
        self.path = path

    def set_http_session(self, http_session: requests.Session) -> requests.Session:
        http_session.auth = _FileBearer(self.path)
        return http_session

    def get_exceptions(self) -> tuple[Any, ...]:
        return ()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FileJWTAuthentication) and other.path == self.path


def patch_dbt_trino(token_file: str) -> None:
    """Make dbt-trino's jwt method read the token from token_file per request.

    dbt-trino builds trino.auth.JWTAuthentication(jwt_token) from the profile,
    looked up on the module at connect time, so replacing that name is enough.
    The profile's jwt_token value is then ignored.
    """

    def factory(_token: str) -> FileJWTAuthentication:
        return FileJWTAuthentication(token_file)

    trino.auth.JWTAuthentication = factory  # type: ignore[assignment,misc]


def connect(t: Trino) -> trino.dbapi.Connection:
    # No user: Trino takes the principal from the token. Sending a user that
    # differs from it would be an impersonation request.
    return trino.dbapi.connect(
        host=t.host,
        port=t.port,
        http_scheme="https",
        auth=FileJWTAuthentication(t.token_file),
        verify=t.ca_file,
        catalog=t.catalog,
        source="opsarray-dbt-runner",
    )


class TrinoUnavailable(Exception):
    """Trino did not finish starting in time."""


def wait_ready(t: Trino) -> None:
    """Block until the coordinator answers /v1/info and is done starting."""
    url = f"https://{t.host}:{t.port}/v1/info"
    deadline = time.monotonic() + READY_TIMEOUT
    waiting = False
    while True:
        try:
            r = requests.get(url, auth=_FileBearer(t.token_file), verify=t.ca_file, timeout=10)
            r.raise_for_status()
            if r.json().get("starting") is False:
                if waiting:
                    log.info("Trino is ready")
                return
            reason = "still starting"
        except requests.RequestException as e:
            reason = str(e)
        if time.monotonic() >= deadline:
            raise TrinoUnavailable(f"Trino was not ready after {READY_TIMEOUT:.0f}s: {reason}")
        if not waiting:
            log.warning("waiting for Trino: %s", reason)
            waiting = True
        time.sleep(READY_INTERVAL)


def is_transient(e: Exception) -> bool:
    """Whether e is a connection or startup error, worth retrying."""
    if isinstance(e, trino.exceptions.TrinoQueryError):
        return e.error_name in _TRANSIENT_ERRORS
    if isinstance(e, trino.exceptions.HttpError):
        # A restarted coordinator answers 404 for the queries it lost. The
        # client gives every status but 502-504 the same class.
        return isinstance(
            e, (trino.exceptions.Http502Error, trino.exceptions.Http503Error, trino.exceptions.Http504Error)
        ) or str(e).startswith("error 404")
    return isinstance(
        e, (trino.exceptions.TrinoConnectionError, requests.ConnectionError, requests.Timeout)
    )


def quote_ident(*parts: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def query(conn: trino.dbapi.Connection, sql: str) -> list[list[Any]]:
    cur = conn.cursor()
    try:
        cur.execute(sql)
        return cur.fetchall()
    finally:
        # Closing cancels an unfinished query, which fails when Trino is gone
        # and would hide the error that matters.
        try:
            cur.close()
        except Exception as e:
            log.debug("closing the cursor failed: %s", e)


def base_tables(conn: trino.dbapi.Connection, catalog: str, namespaces: Iterable[str]) -> list[tuple[str, str]]:
    """Every Iceberg table (not view) in the namespaces, sorted."""
    namespaces = sorted(set(namespaces))
    if not namespaces:
        return []
    sql = (
        f"SELECT table_schema, table_name FROM {quote_ident(catalog, 'information_schema', 'tables')} "
        f"WHERE table_type = 'BASE TABLE' AND table_schema IN ({', '.join(quote_literal(n) for n in namespaces)}) "
        "ORDER BY 1, 2"
    )
    return [(r[0], r[1]) for r in query(conn, sql)]
