FROM apache/superset:4.0.2

USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements-extra.txt
RUN pip install --no-cache-dir -r /app/requirements-extra.txt

COPY superset_config.py /app/pythonpath/superset_config.py
COPY bootstrap.sh /app/bootstrap.sh
COPY provision.py /app/provision.py

RUN chmod 0755 /app/bootstrap.sh

USER superset
WORKDIR /app

EXPOSE 8088

HEALTHCHECK --interval=15s --timeout=10s --start-period=90s --retries=10 \
    CMD curl -fsS http://localhost:8088/health || exit 1

CMD ["/app/bootstrap.sh"]
