FROM alpine:3.20 AS source
WORKDIR /source
RUN apk add --no-cache patch
COPY --from=upstream /app app
COPY upstream.patch upstream.sha256 ./
RUN sha256sum -c upstream.sha256 && patch -p1 -i upstream.patch
COPY app/ app/
# The standalone API has its own uploader, worker and schema. Keep the PG loader in the offline target.
RUN rm app/schema.sql app/schema_knowledge.sql app/ingestion/pipeline.py \
    app/api/chat.py app/api/ingest.py app/api/search.py app/runtime/mcp_probe.py

FROM python:3.12-slim-bookworm AS runtime
WORKDIR /app
COPY --from=upstream /requirements.txt upstream-requirements.txt
COPY requirements-storage.txt .
RUN sed -E '/^(psycopg\[binary\]|langgraph-checkpoint-postgres)[><=]/d' upstream-requirements.txt > requirements.txt && \
    pip install --no-cache-dir --default-timeout=180 --retries 8 -r requirements.txt -r requirements-storage.txt
COPY --from=source /source/app app
COPY tools/rebuild_vectors.py tools/
RUN rm upstream-requirements.txt
ENV PYTHONPATH=/app \
    KNOWLEDGE_AGENT_MODE=true \
    KNOWLEDGE_HTTP_ADDR=0.0.0.0:8000
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]

FROM runtime AS migrate
RUN pip install --no-cache-dir 'psycopg[binary]==3.2.13'
COPY --from=upstream /app/schema_knowledge.sql tools/source_schema.sql
COPY tools/migrate_postgres.py tools/

FROM runtime AS service
