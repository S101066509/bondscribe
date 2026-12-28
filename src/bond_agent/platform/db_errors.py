"""Classify transient database failures without exposing SQL or credentials."""

import psycopg
from sqlalchemy.exc import InterfaceError, OperationalError, SQLAlchemyError

DB_ERRORS = (SQLAlchemyError, psycopg.Error)


def retryable_database_error(error):
    origin = getattr(error, "orig", error)
    state = getattr(origin, "sqlstate", None) or getattr(origin, "pgcode", None)
    if state:
        return state.startswith("08") or state in {
            "40001",
            "40P01",
            "55P03",
            "57P01",
            "57P02",
            "57P03",
            "53300",
        }
    return bool(getattr(error, "connection_invalidated", False)) or isinstance(
        error,
        (
            OperationalError,
            InterfaceError,
            psycopg.OperationalError,
            psycopg.InterfaceError,
        ),
    )
