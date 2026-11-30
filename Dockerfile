# Research assistant API image. Secrets come from env_file at run time, never baked in.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src

WORKDIR /app

# Dependencies first, so code changes do not reinstall them.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src/ ./src/
COPY scripts/ ./scripts/

# Run as a normal user, not root.
RUN useradd --create-home --uid 1000 app && chown -R app:app /app
USER app

EXPOSE 8000

# api.app_factory builds the FastAPI app from the environment. Run state lives in Redis; locks guard each run.
CMD ["uvicorn", "api:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
