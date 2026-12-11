FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg webp && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV VIDEO_STORAGE_DIR=/data/video-data
COPY pyproject.toml ./
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
RUN pip install --no-cache-dir .

EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

