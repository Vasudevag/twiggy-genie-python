import os
from contextlib import contextmanager
from uuid import uuid4

from alembic import command
from alembic.config import Config
from dotenv import load_dotenv
from sqlalchemy.schema import CreateSchema, DropSchema

from .catalogue import ROOT
from .database import open_engine, postgres_url


@contextmanager
def isolated_database():
    """Build an empty schema for a test run and remove just that generated schema afterward."""
    load_dotenv(ROOT / ".env")
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        raise RuntimeError("Set TEST_DATABASE_URL to a PostgreSQL database where the test role can create schemas.")
    url = postgres_url(raw)
    name = f"twiggy_test_{uuid4().hex}"
    options = f"{url.query.get('options', '')} -csearch_path={name}".strip()
    scoped_url = url.update_query_dict({"options": options})
    engine = open_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(name))
        try:
            config = Config(str(ROOT / "alembic.ini"), attributes={"database_url": scoped_url})
            command.upgrade(config, "head")
            yield scoped_url
        finally:
            with engine.begin() as conn:
                conn.execute(DropSchema(name, cascade=True))
    finally:
        engine.dispose()
