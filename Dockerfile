# Single image used by the migrate / ingest / scheduler services (different CMD).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    LA_CONFIG=/etc/log-analyzer/config.yml \
    LA_MIGRATIONS_DIR=/app/migrations

WORKDIR /app

# Install deps first for layer caching. psycopg2-binary ships wheels, so no
# compiler/toolchain is needed on slim.
COPY requirements.txt pyproject.toml ./
COPY src ./src
RUN pip install .

# Migrations are read at runtime by `log-analyzer migrate` via LA_MIGRATIONS_DIR.
COPY migrations /app/migrations

# Drop privileges. The receiver binds 9881 (non-privileged) and needs no files.
RUN useradd --system --no-create-home --uid 10001 logan
USER logan

EXPOSE 9881
ENTRYPOINT ["log-analyzer"]
CMD ["--help"]
