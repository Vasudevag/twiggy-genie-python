import os
from pathlib import Path

from alembic import context
from dotenv import load_dotenv

from twiggy.database import metadata, open_engine, postgres_url

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
config = context.config
url = config.attributes.get("database_url") or os.environ.get("DATABASE_URL")

if context.is_offline_mode():
    context.configure(url=postgres_url(url), target_metadata=metadata, literal_binds=True,
                      compare_type=True, compare_server_default=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = open_engine(url)
    try:
        with engine.connect() as conn:
            context.configure(connection=conn, target_metadata=metadata, compare_type=True,
                              compare_server_default=True)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()
