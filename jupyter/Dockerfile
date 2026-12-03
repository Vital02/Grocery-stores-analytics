FROM quay.io/jupyter/scipy-notebook:2024-10-07

LABEL description="Jupyter для анализа продаж продуктовой сети (ClickHouse)"

USER root

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt \
    && mkdir -p /home/jovyan/figures /home/jovyan/work \
    && chown -R ${NB_UID}:${NB_GID} /home/jovyan/figures /home/jovyan/work

USER ${NB_UID}

WORKDIR /home/jovyan/work
