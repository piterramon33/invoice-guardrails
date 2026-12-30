"""Creates the Postgres tables and the role the API uses. Run it once, as the database's owner:

    INVOICE_OWNER_URL=postgresql+psycopg://... INVOICE_APP_PASSWORD=... \
        python -m invoice_guardrails.setup_database

The API then connects as `invoice_app`, which can do what the store needs and nothing else. It can't
change or delete an event, delete a document, or replace a file that was uploaded.
"""

from __future__ import annotations

import os
import sys

from psycopg import sql
from sqlalchemy import Engine, create_engine

from invoice_guardrails.store import Store

ROLE = "invoice_app"
# The columns that change while a document is processed and reviewed. The file, its hash, who sent
# it and when are written once.
CHANGING = ("status", "version", "invoice", "report", "problem", "saved_key", "updated_at")


def set_up(engine: Engine, password: str) -> None:
    Store(engine).create_tables()
    role = sql.Identifier(ROLE)
    columns = sql.SQL(", ").join(map(sql.Identifier, CHANGING))
    with engine.begin() as conn:
        cursor = conn.connection.cursor()
        exists = cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone()
        verb = sql.SQL("ALTER" if exists else "CREATE")
        cursor.execute(
            sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(verb, role, sql.Literal(password))
        )
        for statement in (
            "ALTER ROLE {role} SET statement_timeout = '10s'",
            "REVOKE ALL ON documents, events FROM {role}",
            "GRANT SELECT, INSERT ON documents, events TO {role}",
            "GRANT UPDATE ({columns}) ON documents TO {role}",
            "GRANT USAGE ON SEQUENCE events_id_seq TO {role}",
        ):
            cursor.execute(sql.SQL(statement).format(role=role, columns=columns))


def main() -> None:
    try:
        url, password = os.environ["INVOICE_OWNER_URL"], os.environ["INVOICE_APP_PASSWORD"]
    except KeyError as error:
        sys.exit(f"{error.args[0]} is not set")
    set_up(create_engine(url, hide_parameters=True), password)
    print(f"The tables are ready, and {ROLE} can use them.")


if __name__ == "__main__":
    main()
