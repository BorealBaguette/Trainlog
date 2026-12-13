"""The history of what was changed through the site, from every worker, in one Postgres
table the owner reads and searches at /admin/logs. Everything else stays in the
container's own logs."""

import logging

from flask import has_request_context, request, session
from sqlalchemy import text

from src import pg

# Area grants, translations, operator edits and supporter payments.
HISTORY = ("roles", "translations", "operators", "bmc")

_INSERT = text(
    "INSERT INTO app_logs (level, logger, message, username, path, exc) "
    "VALUES (:level, :logger, :message, :username, :path, :exc)"
)


class PgLogHandler(logging.Handler):
    def emit(self, record):
        try:
            pg.init_db_engine()
            in_request = has_request_context()
            with pg.pg_session_engine.begin() as conn:
                conn.execute(_INSERT, {
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                    "username": session.get("logged_in") if in_request else None,
                    "path": request.path if in_request else None,
                    "exc": logging.Formatter().formatException(record.exc_info) if record.exc_info else None,
                })
        except Exception:
            self.handleError(record)


def install():
    handler = PgLogHandler(logging.INFO)
    for name in HISTORY:
        logging.getLogger(name).addHandler(handler)


def search(level=None, logger=None, username=None, q=None, since=None, until=None, limit=200, before_id=None):
    where, params = [], {"limit": limit}
    if level:
        where.append("level = :level")
        params["level"] = level
    if logger:
        where.append("logger = :logger")
        params["logger"] = logger
    if username:
        where.append("username = :username")
        params["username"] = username
    if q:
        where.append("(message ILIKE :q OR exc ILIKE :q OR path ILIKE :q)")
        params["q"] = f"%{q}%"
    if since:
        where.append("ts >= :since")
        params["since"] = since
    if until:
        where.append("ts < CAST(:until AS date) + 1")
        params["until"] = until
    if before_id:
        where.append("id < :before_id")
        params["before_id"] = before_id
    sql = "SELECT id, ts, level, logger, message, username, path, exc FROM app_logs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT :limit"
    with pg.pg_session() as s:
        return [dict(r._mapping) for r in s.execute(text(sql), params)]
