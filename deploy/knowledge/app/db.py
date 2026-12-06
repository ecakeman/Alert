"""MySQL persistence for the standalone Knowledge Agent."""
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.config import settings


engine = create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True, isolation_level='READ COMMITTED',
                       connect_args={'init_command': "SET time_zone='+00:00'"})
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_knowledge_db() -> None:
    schema = Path(__file__).with_name('mysql_schema.sql').read_text(encoding='utf-8')
    with engine.begin() as conn:
        for statement in schema.split(';'):
            if statement.strip():
                conn.execute(text(statement))
