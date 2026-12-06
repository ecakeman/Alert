"""MySQL persistence for the standalone Knowledge Agent."""
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.config import settings


engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True, isolation_level='READ COMMITTED',
                       connect_args={'init_command': "SET time_zone='+00:00'"})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

# A readiness probe must finish even when the business pool is full or MySQL stops answering.
_readiness_engine = create_engine(settings.database_url, poolclass=NullPool, hide_parameters=True,
                                  connect_args={'connect_timeout': 1, 'read_timeout': 1, 'write_timeout': 1})


def database_available() -> bool:
    try:
        with _readiness_engine.connect() as conn:
            return conn.exec_driver_sql('SELECT 1').scalar_one() == 1
    except SQLAlchemyError:
        return False


def init_knowledge_db() -> None:
    schema = Path(__file__).with_name('mysql_schema.sql').read_text(encoding='utf-8')
    with engine.begin() as conn:
        for statement in schema.split(';'):
            if statement.strip():
                conn.execute(text(statement))
