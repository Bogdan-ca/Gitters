# GreenShift — single image, runs either the FastAPI backend or the
# Streamlit dashboard depending on the container command.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

WORKDIR /app

# Build deps for pandas/pyarrow wheels on aarch64 fallback paths; kept minimal.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential curl \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY . .

# Persist the SQLite DB outside the image layer so data survives restarts.
ENV GREENSHIFT_DB=/data/greenshift.db
RUN mkdir -p /data

EXPOSE 8000 8501

# Default to the API; docker-compose overrides this for the dashboard service.
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
