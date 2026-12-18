FROM node:22-bookworm-slim AS opencode
RUN npm install --global @opencode/cli@2.6.0

FROM python:3.12-slim-bookworm
COPY --from=opencode /usr/local/bin/node /usr/local/bin/node
COPY --from=opencode /usr/local/lib/node_modules/@opencode /usr/local/lib/node_modules/@opencode
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s ../lib/node_modules/@opencode/cli/bin/opencode.exe /usr/local/bin/opencode \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir \
        'pytest>=8.3,<9' pytest-mock 'openpyxl>=3.1,<4' defusedxml 'polars>=1.25,<2'
ENV PATH="/opt/venv/bin:${PATH}" HOME=/tmp/home PYTHONDONTWRITEBYTECODE=1
COPY relay.py /opt/orchestrator/relay.py
USER 1000:1000
