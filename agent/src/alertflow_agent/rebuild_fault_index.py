"""Rebuild Chroma fault vectors from MySQL's currently published immutable revisions."""

import argparse
import asyncio
import logging
import uuid
from collections import defaultdict

from alertflow_agent.db import connect
from alertflow_agent.fault_vectors import FaultVectors, model_dimension
from alertflow_agent.textutil import embed

LOGGER = logging.getLogger(__name__)


async def rebuild(conn, batch_size: int = 128, *, after_fd: str = '') -> int:
    if not 1 <= batch_size <= 1024:
        raise ValueError('batch size must be between 1 and 1024')
    last_fd = str(uuid.UUID(after_fd)) if after_fd else ''
    count = 0
    collections = {}
    while True:
        async with conn.cursor() as cur:
            await cur.execute('''
                SELECT d.fd_id,d.service_id,r.index_revision,r.search_text,r.embedding_model
                FROM fault_documents d JOIN fault_document_revisions r
                  ON d.published_revision=r.index_revision AND d.fd_id=r.fd_id
                WHERE d.index_status='READY' AND d.fd_id>%s ORDER BY d.fd_id LIMIT %s
            ''', (last_fd, batch_size))
            rows = await cur.fetchall()
        if not rows:
            return count
        by_dimension = defaultdict(list)
        for _, service, revision, text, model in rows:
            dimension = model_dimension(model)
            by_dimension[dimension].append((revision, service, embed(text, dimension)))
        for dimension, records in by_dimension.items():
            if dimension not in collections:
                collections[dimension] = FaultVectors(dimension=dimension)
            await collections[dimension].upsert_batch(records)
        count += len(rows)
        last_fd = rows[-1][0]
        LOGGER.info('Confirmed %d vectors this run. Resume cursor --after-fd %s', count, last_fd)


async def _main(batch_size: int, after_fd: str):
    conn = await connect()
    try:
        count = await rebuild(conn, batch_size, after_fd=after_fd)
        print(f'Rebuilt {count} published fault document vectors.')
    finally:
        conn.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch-size', type=int, default=128)
    parser.add_argument('--after-fd', default='', help='resume after the last confirmed FD cursor for this rebuild')
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    LOGGER.setLevel(logging.INFO)
    asyncio.run(_main(args.batch_size, args.after_fd))
