FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=upstream /requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --default-timeout=180 --retries 8 -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com -r /app/requirements.txt
COPY --from=upstream /app /app/app

# psycopg sends the result as an untyped parameter. Casting also handles SQL NULL;
# PostgreSQL cannot infer its type from the upstream CASE's first IS NULL operand.
RUN set -eu; \
    source=app/api/a2a.py; \
    old='result_json=CASE WHEN :result IS NULL THEN NULL ELSE CAST(:result AS jsonb) END,'; \
    new='result_json=CAST(:result AS jsonb),'; \
    test "$(grep -Fc "$old" "$source")" = 1; \
    sed -i "s/$old/$new/" "$source"; \
    grep -Fq "$new" "$source"

ENV PYTHONPATH=/app \
    KNOWLEDGE_HTTP_ADDR=0.0.0.0:8000
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
