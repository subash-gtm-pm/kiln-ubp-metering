FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    KILN_DATABASE_URL=sqlite:////data/kiln.db \
    KILN_STRIPE_MODE=mock \
    KILN_STRIPE_WEBHOOK_SECRET=whsec_dev_change_me

RUN apt-get update && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE alembic.ini ./
COPY kiln ./kiln
COPY config ./config
COPY alembic ./alembic
COPY scripts ./scripts
RUN pip install --no-cache-dir ".[postgres]"

RUN mkdir -p /data
EXPOSE 8741
VOLUME ["/data"]
CMD ["sh", "-c", "python -m kiln.bootstrap demo && uvicorn kiln.api:app --host 0.0.0.0 --port 8741"]
