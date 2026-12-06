"""Read the embedding model that determines the index for this operation."""
from sqlalchemy import text

from app.config import settings
from app.db import engine


ACTIVE_MODEL_SQL = "COALESCE(NULLIF((SELECT `value` FROM system_config WHERE `key`='embed.model'), ''), :default_model)"


def current_model() -> str:
    with engine.connect() as conn:
        return conn.execute(text(f'SELECT {ACTIVE_MODEL_SQL}'), {'default_model': settings.embed_model}).scalar_one()
