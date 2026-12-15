from __future__ import annotations

import os

import pytest

os.environ.setdefault("BOT_TOKEN", "42:TEST")
os.environ.setdefault("OWNER_IDS", "1000")
os.environ.setdefault("DEFAULT_TIMEZONE", "Asia/Tashkent")
# В тестах сеть к OpenAI не используется: ИИ включают точечно с подменой ответов
os.environ.setdefault("AI_DISABLED", "1")

from bolta.db.base import Database  # noqa: E402
from bolta.db.models import Base, User  # noqa: E402
from bolta.domain.statuses import Perm, Role, UserStatus  # noqa: E402
from bolta.services.settings import set_setting  # noqa: E402

# TEST_DATABASE_URL=postgresql+asyncpg://postgres@localhost:5432/bolta_test — прогон на PostgreSQL
# (scripts/dev_postgres.sh поднимает локальный сервер). По умолчанию — SQLite во временном файле.
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


async def make_db(tmp_dir) -> Database:
    d = Database(TEST_DATABASE_URL or f"sqlite+aiosqlite:///{tmp_dir / 'test.db'}")
    if TEST_DATABASE_URL:
        async with d.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await d.init(create_schema=True)
    else:
        await d.init()
    return d


@pytest.fixture
async def db(tmp_path):
    d = await make_db(tmp_path)
    async with d.session() as s:
        await set_setting(s, "quiet_hours", None)  # тесты не зависят от времени суток
    yield d
    await d.close()


@pytest.fixture
async def people(db):
    """Главный администратор, администратор и два сотрудника."""
    async with db.session() as s:
        owner = User(tg_id=1000, display_name="Шеф", role=Role.OWNER, status=UserStatus.ACTIVE, perms=[])
        admin = User(tg_id=2000, display_name="Админ", role=Role.ADMIN, status=UserStatus.ACTIVE,
                     perms=[Perm.CREATE_TASKS.value])
        aziz = User(tg_id=3000, display_name="Азиз — сборка", tg_username="aziz", role=Role.EMPLOYEE,
                    status=UserStatus.ACTIVE, perms=[])
        bek = User(tg_id=4000, display_name="Бек — монтаж", role=Role.EMPLOYEE, status=UserStatus.ACTIVE, perms=[])
        s.add_all([owner, admin, aziz, bek])
    return {"owner": owner, "admin": admin, "aziz": aziz, "bek": bek}
