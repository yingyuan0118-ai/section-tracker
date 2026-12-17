FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scripts/ ./scripts/
WORKDIR /app/scripts
CMD ["sh", "-c", "uvicorn bot_webhook:app --host 0.0.0.0 --port ${PORT:-8080}"]
