FROM python:3.13.18-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90
WORKDIR /app
COPY requirements.txt .
# pip is only needed for this step, so neither it nor the copy bundled for
# ensurepip stays in the image.
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
  && pip uninstall -y pip \
  && rm -rf /usr/local/lib/python3.13/ensurepip
COPY src ./src
# Alembic migrations live alongside the app so they run inside the deployed image, as an explicit
# operator step with a privileged URL (the service's own DATABASE_URL is read-only). Export
# MIGRATION_DATABASE_URL in the shell and pass the name only, so the URL stays off the command line:
#   docker compose run --rm -e MIGRATION_DATABASE_URL fastapi alembic upgrade head
# The runtime container itself never invokes alembic.
COPY alembic ./alembic
COPY alembic.ini .
# Run as an unprivileged user.
RUN useradd --system --uid 10001 --create-home app
USER app
EXPOSE 8000
# Gunicorn reads its worker count from WEB_CONCURRENCY; override it to suit the host.
ENV WEB_CONCURRENCY=4
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)"
CMD ["gunicorn", "-k", "uvicorn.workers.UvicornWorker", "--bind", "0.0.0.0:8000", "src.main:app"]
