"""Re-embed current READY children from MySQL and rebuild their Chroma index offline."""
import argparse
import json
from itertools import groupby

from sqlalchemy import text

from app import chroma_store
from app.config import settings
from app.db import engine
from app.ingestion.embedder import embed_texts


_CURRENT = """FROM doc_chunk c JOIN document d ON d.id=c.doc_id
    JOIN document_version v ON v.id=c.document_version_id AND v.document_id=d.id
    WHERE NOT c.is_parent AND v.status='READY' AND d.current_version_id=v.id"""


def rebuild(apply: bool, batch_size: int = 64) -> dict:
    if not 1 <= batch_size <= 128:
        raise ValueError('batch size must be between 1 and 128')
    index = chroma_store.collection_name()
    with engine.connect() as conn:
        total = conn.execute(text('SELECT COUNT(*) ' + _CURRENT)).scalar_one()
    summary = {'collection': index, 'current_children': total, 'indexed': 0}
    if not apply or not total:
        return summary
    if not chroma_store.embeddings_enabled():
        raise ValueError('configure an embedding API key to rebuild current vectors')

    after = 0
    select = text('SELECT c.id, c.content, c.doc_id, c.document_version_id, d.space_id ' + _CURRENT +
                  ' AND c.id>:after ORDER BY c.id LIMIT :limit')
    while True:
        with engine.connect() as conn:
            rows = conn.execute(select, {'after': after, 'limit': batch_size}).fetchall()
        if not rows:
            break
        vectors = embed_texts([row.content for row in rows])
        if len(vectors) != len(rows) or any(len(vector) != settings.embed_dim for vector in vectors):
            raise ValueError('embedding response has unexpected count or dimension')
        pairs = zip(rows, vectors, strict=True)
        for (doc_id, version_id, space), group in groupby(pairs, key=lambda pair: pair[0][2:]):
            children = [(row.id, vector) for row, vector in group]
            chroma_store.write_children(doc_id, version_id, space, children, index=index)
        with engine.begin() as conn:
            conn.execute(text('UPDATE doc_chunk SET embedding_collection=:index WHERE id=:id'),
                         [{'index': index, 'id': row.id} for row in rows])
        summary['indexed'] += len(rows)
        after = rows[-1].id
    if summary['indexed'] != total:
        raise RuntimeError('current corpus changed during rebuild; pause writers and retry')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='call the configured model and write the index')
    parser.add_argument('--batch-size', type=int, default=64)
    args = parser.parse_args()
    print(json.dumps(rebuild(args.apply, args.batch_size), ensure_ascii=False))
