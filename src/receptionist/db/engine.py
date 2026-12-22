from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from receptionist.config import get_settings
from receptionist.db.connection import build_connect_args

_settings = get_settings()


def _get_engine_kwargs() -> dict:
    kwargs: dict = {
        "echo": _settings.is_development,
        # Statement parameters hold customer names, emails and phone numbers.
        "hide_parameters": True,
        "connect_args": build_connect_args(_settings),
    }
    if not _settings.database_url_async.startswith("sqlite"):
        kwargs.update(pool_size=20, max_overflow=10, pool_pre_ping=True, pool_recycle=3600)
    return kwargs


engine = create_async_engine(
    _settings.database_url_async,
    **_get_engine_kwargs(),
)

async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncSession:
    async with async_session_factory() as session:
        yield session
