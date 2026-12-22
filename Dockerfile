# gexdash, served by uvicorn on 0.0.0.0:8420 inside the container.
# Built and run by compose.yaml beside its Postgres database; see README.md.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, from pyproject.toml alone, so a code change does not
# reinstall them. tzdata: the slim image has no zone files, and every
# session boundary is computed in America/New_York.
COPY pyproject.toml README.md LICENSE ./
RUN mkdir gexdash && touch gexdash/__init__.py \
 && pip install ".[postgres]" tzdata \
 && pip uninstall -y gexdash \
 && rm -rf gexdash

COPY gexdash ./gexdash
RUN pip install --no-deps . \
 && useradd --uid 1000 --create-home --shell /usr/sbin/nologin gexdash \
 && mkdir -p /data && chown gexdash /data

USER gexdash
ENV GEXDASH_HOME=/data \
    GEXDASH_HOST=0.0.0.0 \
    GEXDASH_PORT=8420
EXPOSE 8420
CMD ["gexdash"]
