from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from bolta.db.models import Base

log = logging.getLogger(__name__)


class Database:
    def __init__(self, url: str):
        self.url = url
        kwargs = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"timeout": 30}
        if not url.startswith("sqlite"):
            kwargs["pool_pre_ping"] = True  # Railway/облако может рвать простаивающие соединения
        self.engine: AsyncEngine = create_async_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(self.engine.sync_engine, "connect")
            def _pragma(dbapi_conn, _):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()

        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessionmaker() as s:
            try:
                yield s
                await s.commit()
            except BaseException:
                await s.rollback()
                raise

    async def init(self, create_schema: bool | None = None) -> None:
        """SQLite (разработка, тесты) — схема создаётся сама. PostgreSQL — схемой управляет Alembic
        (`alembic upgrade head` перед запуском), здесь только проверяется защита журнала."""
        if create_schema is None:
            create_schema = self.engine.dialect.name == "sqlite"
        async with self.engine.begin() as conn:
            if create_schema:
                await conn.run_sync(Base.metadata.create_all)
            if self.engine.dialect.name == "postgresql":
                # Журнал событий нельзя изменить или удалить даже напрямую через SQL
                await conn.execute(text(
                    """
                    CREATE OR REPLACE FUNCTION bolta_audit_immutable() RETURNS trigger AS $$
                    BEGIN RAISE EXCEPTION 'audit_events is append-only'; END;
                    $$ LANGUAGE plpgsql;
                    """
                ))
                await conn.execute(text("DROP TRIGGER IF EXISTS audit_events_immutable ON audit_events"))
                await conn.execute(text(
                    "CREATE TRIGGER audit_events_immutable BEFORE UPDATE OR DELETE ON audit_events "
                    "FOR EACH ROW EXECUTE FUNCTION bolta_audit_immutable()"
                ))
        log.info("database ready (%s)", self.engine.dialect.name)

    async def close(self) -> None:
        await self.engine.dispose()
