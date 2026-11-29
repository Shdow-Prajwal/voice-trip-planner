FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRIP_PUBLIC_MCP=1 \
    TRIP_DATA_DIR=/app/data \
    TRIP_KEYS_DIR=/app/keys \
    TRIP_DB=/app/data/trip.db

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY agent ./agent
COPY demo ./demo
COPY README.md ./

RUN mkdir -p /app/data /app/keys

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
