"""What several test files share: the sample files, and a database."""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from evals.synthetic.generate import write
from invoice_guardrails.store import Store

# Postgres runs in CI. The owner's role empties the tables, which the app's role can't do.
APP_URL = os.getenv("INVOICE_TEST_DATABASE_URL")
OWNER_URL = os.getenv("INVOICE_TEST_OWNER_URL")


@pytest.fixture(scope="session")
def sample_file(tmp_path_factory):
    """Each sample is written once for all the tests that read it: a photo takes a while."""
    folder, written = tmp_path_factory.mktemp("samples"), {}

    def get(case):
        if case.id not in written:
            written[case.id] = write(case, folder)
        return written[case.id]

    return get


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    """An empty store. Every test runs on both databases where there is a Postgres."""
    if request.param == "sqlite":
        store = Store.from_url(f"sqlite:///{tmp_path / 'test.db'}")
        store.create_tables()
    else:
        if not (APP_URL and OWNER_URL):
            # A skipped test looks like a pass, so CI says that it must have a database.
            if os.getenv("INVOICE_REQUIRE_DATABASE"):
                pytest.fail("there is no Postgres to test with")
            pytest.skip("no Postgres here; CI has one")
        store = Store.from_url(APP_URL)
        owner = create_engine(OWNER_URL)
        try:
            with owner.begin() as conn:
                conn.execute(text("TRUNCATE events, documents"))
        except OperationalError:
            pytest.fail("the Postgres in INVOICE_TEST_OWNER_URL doesn't answer")
        finally:
            owner.dispose()
    yield store
    store.engine.dispose()
