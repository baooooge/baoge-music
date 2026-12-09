FROM python:3.11-slim

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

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
    gosu \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --create-home --shell /bin/bash botuser && \
    mkdir -p /app/data /app/uploads && \
    chown -R botuser:botuser /app

COPY --chown=botuser:botuser bot/ ./bot/

ENTRYPOINT ["sh", "-c", "mkdir -p /app/data /app/uploads && chown -R botuser:botuser /app/data /app/uploads 2>/dev/null || true; exec gosu botuser \"$@\"", "--"]
CMD ["python", "bot/main.py"]