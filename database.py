import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DATABASE_URL = f"sqlite:///{(BASE_DIR / 'mail.db').as_posix()}"
DATABASE_URL = os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_sqlite_database_path() -> Path:
    if engine.url.get_backend_name() != "sqlite":
        raise RuntimeError("当前仅支持 SQLite 数据库文件操作")

    database_name = engine.url.database
    if not database_name or database_name == ":memory:":
        raise RuntimeError("当前数据库文件路径不可用")

    database_path = Path(database_name).expanduser()
    if not database_path.is_absolute():
        database_path = (BASE_DIR / database_path).resolve()

    return database_path
