# CityLinc Calling Agent - Production Staging Container
FROM python:3.11-slim

# Prevent Python from writing .pyc files and buffer stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install Python layered requirements
COPY requirements-base.txt requirements-webrtc.txt requirements-redis.txt requirements-audio-fallbacks.txt requirements-prod.txt /app/
RUN pip install --no-cache-dir -r requirements-prod.txt

# Copy application source code
COPY . /app

# Create persistent subdirectories and non-root application user (UID 1000)
RUN mkdir -p /app/data/sqlite /app/data/tts_cache /app/logs /app/backend/app/static/audio_cache \
    && useradd -m -u 1000 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Default command: 4-worker Uvicorn cluster
CMD ["python", "-m", "uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]
