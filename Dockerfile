FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip install . \
    && useradd --create-home --uid 10001 mfp \
    && mkdir -p /data \
    && chown mfp:mfp /data

USER mfp

# With MFP_PUBLIC_URL and MFP_AUTH_PASSWORD_HASH set, `--http` turns on OAuth,
# binds 0.0.0.0 and listens on $PORT (Cloud Run sets it).
CMD ["mfp-mcp", "--http"]
