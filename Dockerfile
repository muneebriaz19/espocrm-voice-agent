FROM mcr.microsoft.com/playwright/python:v1.65.2-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY voice_agent/ ./voice_agent/

ENV HEADLESS=true \
    PORT=8000 \
    TRACE_DIR=/app/traces \
    PYTHONUNBUFFERED=1

RUN mkdir -p /app/traces && chown -R pwuser:pwuser /app
USER pwuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)"

CMD ["python", "-m", "voice_agent", "--serve"]