import json
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, unquote, urlsplit

import asyncmy


def connection_options(dsn: str | None = None) -> dict:
    url = urlsplit(dsn or os.environ["ALERTFLOW_DATABASE_URL"])
    if url.scheme not in {"mysql", "mysql+asyncmy"} or not url.path.strip("/"):
        raise ValueError("ALERTFLOW_DATABASE_URL must specify a MySQL database")
    options = {
        "host": url.hostname or "localhost", "port": url.port or 3306,
        "user": unquote(url.username or ""), "password": unquote(url.password or ""),
        "database": unquote(url.path[1:]), "charset": "utf8mb4", "autocommit": True,
        "init_command": "SET SESSION time_zone = '+00:00', transaction_isolation = 'READ-COMMITTED'",
    }
    query = parse_qs(url.query)
    if "unix_socket" in query:
        options["unix_socket"] = query["unix_socket"][0]
    if "ssl_ca" in query:
        import ssl
        options["ssl"] = ssl.create_default_context(cafile=query["ssl_ca"][0])
    return options


async def connect(dsn: str | None = None):
    return await asyncmy.connect(**connection_options(dsn))


@asynccontextmanager
async def transaction(conn):
    await conn.begin()
    try:
        yield
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


def read_json(value):
    return json.loads(value) if isinstance(value, (bytes, str)) else value
