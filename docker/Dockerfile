FROM python:3.14-slim AS builder

WORKDIR /build

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.14-slim

WORKDIR /app

# libfribidi lets Pillow's text layout (raqm) shape Arabic and Devanagari on
# report preview cards (app/og); Pillow's wheels load it at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends libfribidi0 && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local
COPY . .

RUN useradd -r -s /bin/false sloptotal && \
    mkdir -p /app/models /app/data && \
    chown -R sloptotal:sloptotal /app/models /app/data

USER sloptotal

ENV HF_HOME=/app/models
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
