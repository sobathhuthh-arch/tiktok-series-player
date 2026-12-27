FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    HEADLESS=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    BROWSER_PROFILE_DIR=/data/browser_profile \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# base tools + chromium system libraries
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tini \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

# only app code goes in: no cookies, no token, no browser_profile
COPY server.py resolver.py player.html ./

EXPOSE 8080

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "server.py"]
