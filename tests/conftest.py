"""Tests run against a real PostgreSQL (`docker compose up -d db` creates planner_test) and fakes for
every outside API. No test sends a message or places a call."""

import os

os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://planner:planner@localhost:5432/planner_test"
)
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "test-secret"

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import db, worker  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated():
    """Build the schema with the real migration, so the migration itself is tested."""
    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(os.path.dirname(__file__), "..", "migrations"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(autouse=True)
async def clean(migrated):
    async with db.session() as s, s.begin():
        tables = ", ".join(t.name for t in db.Base.metadata.sorted_tables)
        await s.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    worker.HANDLERS.clear()
    worker.on_final_failure = None
    yield


async def make_user(tg_user_id: int = 111, **kw) -> db.User:
    async with db.session() as s, s.begin():
        user = db.User(tg_user_id=tg_user_id, tg_chat_id=tg_user_id, first_name="Asha", **kw)
        s.add(user)
        await s.flush()
        await s.refresh(user)
    return user
