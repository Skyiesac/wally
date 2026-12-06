FROM python:3.14-slim-bookworm AS api

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/python -m pip install --no-cache-dir -r requirements.txt
ENV PATH="/opt/venv/bin:${PATH}"
COPY app ./app

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM ghcr.io/astral-sh/uv:0.12.19 AS uv
FROM ghcr.io/cirruslabs/flutter:3.41.7 AS worker

COPY --from=uv /uv /usr/local/bin/uv
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRADLE_USER_HOME=/root/.gradle \
    PUB_CACHE=/root/.pub-cache
WORKDIR /app
RUN sdkmanager "platforms;android-36" "build-tools;36.0.0" "ndk;28.2.13676358"
RUN flutter precache --web
COPY requirements.txt .
RUN uv venv --python 3.14 /opt/venv \
    && uv pip install --no-cache --python /opt/venv/bin/python -r requirements.txt
COPY app ./app

CMD ["celery", "-A", "app.tasks.celery_app:celery_app", "worker", "--loglevel=INFO", "--concurrency=1"]
