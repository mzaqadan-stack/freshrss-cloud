FROM freshrss/freshrss:latest

RUN apt-get update && \
    apt-get install --no-install-recommends -y \
        python3 \
        python3-venv \
        sqlite3 \
        curl && \
    python3 -m venv /opt/hf-venv && \
    /opt/hf-venv/bin/pip install --no-cache-dir "huggingface_hub>=0.23.0" && \
    rm -rf /var/lib/apt/lists/*

COPY hf_sync.py /usr/local/bin/hf_sync.py
COPY entrypoint-hf.sh /usr/local/bin/entrypoint-hf.sh
RUN chmod 0755 /usr/local/bin/hf_sync.py /usr/local/bin/entrypoint-hf.sh

COPY . /tmp/build-ctx
RUN if [ -d /tmp/build-ctx/custom-freshrss ] && \
       find /tmp/build-ctx/custom-freshrss -type f ! -name '.gitkeep' ! -name 'README.txt' | grep -q .; then \
        cp -a /tmp/build-ctx/custom-freshrss/. /var/www/FreshRSS/ && \
        rm -f /var/www/FreshRSS/.gitkeep /var/www/FreshRSS/README.txt && \
        chown -R root:www-data /var/www/FreshRSS; \
    fi && \
    rm -rf /tmp/build-ctx

RUN printf '<?php\nhttp_response_code(200);\nheader("Content-Type: text/plain; charset=utf-8");\necho "ok\\n";\n' \
        > /var/www/FreshRSS/p/healthz.php && \
    chown root:www-data /var/www/FreshRSS/p/healthz.php && \
    chmod 0644 /var/www/FreshRSS/p/healthz.php

ENV TZ=Africa/Cairo \
    HF_REPO_ID="mzaqadann/freshrss-backup" \
    FRESHRSS_LANGUAGE="ar" \
    CRON_MIN="*/15" \
    HF_SYNC_INTERVAL="300"

ENTRYPOINT ["/usr/local/bin/entrypoint-hf.sh"]
