FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src
RUN pip install --no-cache-dir -e ".[server]"

EXPOSE 8100
CMD ["podtrans", "coordinator", "--host", "0.0.0.0", "--port", "8100", "--cluster-dir", "/data"]
