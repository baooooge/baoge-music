FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    libopus-dev \
    build-essential \
    libffi-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --shell /bin/bash botuser && \
    mkdir -p /app/data /app/uploads && \
    chown -R botuser:botuser /app

COPY --chown=botuser:botuser bot/ ./bot/

USER botuser

CMD ["python", "bot/main.py"]