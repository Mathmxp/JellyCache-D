FROM python:3.11-slim
LABEL org.opencontainers.image.title="JellyCache-D" \
      org.opencontainers.image.description="Jellyfin Continue Watching caching for Unraid" \
      org.opencontainers.image.source="https://github.com/Mathmxp/JellyCache-D"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 JELLYCACHE_WRITE_MODE=preview
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core/ core/
COPY templates/jellycache-d.xml templates/jellycache-d.xml
COPY web/ web/
COPY jellycache.py LICENSE.txt ./
EXPOSE 5757
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5757/api/health', timeout=3).close()"
CMD ["python", "-m", "uvicorn", "web.main:app", "--host", "0.0.0.0", "--port", "5757"]
