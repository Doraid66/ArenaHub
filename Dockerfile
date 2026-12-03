# ArenaHub API image
FROM python:3.12-slim

# Don't write .pyc files, print logs immediately, keep the image small.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first: Docker caches this layer, so rebuilding after a
# code change is fast as long as requirements.txt didn't change.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Let appuser update source files when Compose Watch syncs changes.
COPY --chown=1000:1000 . .

# Windows editors can leave CRLF endings in the Linux entrypoint script.
RUN sed -i 's/\r$//' scripts/start.sh

# Run as a normal user, not root.
RUN useradd --create-home --uid 1000 appuser \
    && install -d -o appuser -g appuser /var/lib/mock-payments
USER appuser

EXPOSE 8000

# Migrate the database, load demo data, then start the API.
CMD ["sh", "scripts/start.sh"]
