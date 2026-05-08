FROM python:3.12-slim

# System deps: PDF processing (poppler) + OCR (tesseract FR+EN)
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils \
    tesseract-ocr \
    tesseract-ocr-fra \
    tesseract-ocr-eng \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Non-root user matching host uid 1000
RUN useradd -m -u 1000 -s /bin/bash agent

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/

# entrypoint creates data subdirs at runtime (needed when volume is mounted)
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh && chown -R agent:agent /app

USER agent

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

EXPOSE 8091

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:8091/health || exit 1

ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["python", "-m", "src.main"]
