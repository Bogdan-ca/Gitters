FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    GREENSHIFT_DB=/data/greenshift.db \
    GREENSHIFT_API=http://127.0.0.1:8000 \
    GREENSHIFT_BENCH=/app/benchmarks/results.csv \
    PORT=7860

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential curl \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . .

RUN mkdir -p /data && chmod -R 777 /data

EXPOSE 7860

CMD ["bash", "deploy/huggingface/start.sh"]
