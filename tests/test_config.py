import pytest

from app.config import Settings


@pytest.mark.parametrize("given", [
    "postgres://u:p@host:5432/db",
    "postgresql://u:p@host:5432/db",
    "postgresql+asyncpg://u:p@host:5432/db",
])
def test_database_url_gets_the_asyncpg_driver(given):
    assert Settings(database_url=given).database_url == "postgresql+asyncpg://u:p@host:5432/db"
