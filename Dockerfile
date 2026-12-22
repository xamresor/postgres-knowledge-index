# syntax=docker/dockerfile:1
# Knowledge Index for a shared server: ki-http with graphify (and rustworkx), qmd and the Postgres driver in one image.
# With Postgres: docker/compose.postgres.yml (database, embedding server, KI), docs/docker.md.
# Build:  docker build -t knowledge-index:local .
# Run:    docker/compose.example.yml, docs/docker.md.
# A local single-user install does not need this image: `uv tool install knowledge-index`.
#
# Every version is pinned. Change a version here and rebuild; tests/test_docker.py checks the pins.

# --- Node stage: qmd (docs search) and the run_code sandbox packages ---------------------------------
FROM node:24.22.2-bookworm-slim AS node
ARG QMD_VERSION=2.5.3
# The llama.cpp builds for CUDA and Vulkan are about 670 MB, and a server CPU does not use them.
# KEEP_GPU=1 keeps them; then also run the container with QMD_FORCE_CPU=0.
ARG KEEP_GPU=0
RUN npm install -g --no-audit --no-fund "@tobilu/qmd@${QMD_VERSION}" \
 && npm cache clean --force \
 && if [ "$KEEP_GPU" != 1 ]; then rm -rf /usr/local/lib/node_modules/@tobilu/qmd/node_modules/@node-llama-cpp/*-cuda* \
      /usr/local/lib/node_modules/@tobilu/qmd/node_modules/@node-llama-cpp/*-vulkan; fi \
 && node -e "require('/usr/local/lib/node_modules/@tobilu/qmd/node_modules/better-sqlite3')(':memory:').close()"  # the native binary loads
COPY sandbox/package.json sandbox/package-lock.json /sandbox/
RUN cd /sandbox && npm ci --ignore-scripts --no-audit --no-fund && npm cache clean --force

# --- Python stage: graphify with rustworkx, and the knowledge-index package, in one venv -------------
FROM python:3.13.18-slim-bookworm AS py
ARG GRAPHIFY_VERSION=0.9.25
ARG RUSTWORKX_VERSION=0.18.1
ARG HATCHLING_VERSION=1.32.4
# The Postgres backend (KI_DATABASE_URL). The binary wheel brings its own libpq, so no apt package.
ARG PSYCOPG_VERSION=3.3.9
# An OpenAPI spec in YAML as a route table (`routes = "openapi.yaml"`, bin/openapi.py).
ARG PYYAML_VERSION=6.0.3
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN python -m venv /opt/ki \
 && /opt/ki/bin/pip install "graphifyy==${GRAPHIFY_VERSION}" "rustworkx==${RUSTWORKX_VERSION}" \
      "psycopg[binary]==${PSYCOPG_VERSION}" "PyYAML==${PYYAML_VERSION}"
COPY . /src
# A checkout on Windows may have CRLF line endings (git autocrlf, a zip download): scripts need LF in Linux.
RUN find /src -type f \( -path '/src/bin/*' -o -name '*.py' -o -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.toml' -o -name '*.sql' -o -name '*.txt' -o -name '*.json' -o -name '*.md' -o -name '*.yml' \) -exec sed -i 's/\r$//' {} +
RUN /opt/ki/bin/pip install "hatchling==${HATCHLING_VERSION}" \
 && /opt/ki/bin/pip install --no-build-isolation /src \
 && /opt/ki/bin/pip uninstall -y hatchling
# The sandbox packages go next to runner.mjs inside the installed package (read-only at run time).
COPY --from=node /sandbox/node_modules /tmp/sandbox-node_modules
RUN site="$(/opt/ki/bin/python -c 'import knowledge_index, os; print(os.path.dirname(os.path.dirname(knowledge_index.__file__)))')" \
 && mv /tmp/sandbox-node_modules "$site/sandbox/node_modules" \
 && ln -s "$site/sandbox" /opt/ki/sandbox \
 && ln -s "$site/bin" /opt/ki/scripts       # e.g. node /opt/ki/scripts/embed_server.mjs

# --- Runtime -----------------------------------------------------------------------------------------
FROM python:3.13.18-slim-bookworm
LABEL org.opencontainers.image.title="knowledge-index" \
      org.opencontainers.image.description="Shared Knowledge Index server: ki-http, graphify, qmd" \
      org.opencontainers.image.source="https://github.com/xamresor/postgres-knowledge-index" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      io.modelcontextprotocol.server.name="io.github.xamresor/postgres-knowledge-index"
# rsync puts the docs into the temporary folder the doc index reads, git lets ki-refresh read the HEADs of the read-only checkouts,
# ripgrep makes grep fast. EXTRACTORS read the text of PDF (poppler), office files (pandoc; catdoc for the .doc
# and .xls of 1997-2003) and scans (tesseract, English); an empty value leaves them out. EXTRA_PACKAGES adds Debian packages, e.g. OCR languages:
#   docker build --build-arg EXTRA_PACKAGES="tesseract-ocr-deu tesseract-ocr-fra" .
ARG EXTRACTORS="poppler-utils pandoc tesseract-ocr catdoc"
ARG EXTRA_PACKAGES=""
RUN apt-get update \
 && apt-get install -y --no-install-recommends rsync git ripgrep ca-certificates libstdc++6 $EXTRACTORS $EXTRA_PACKAGES \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system safe.directory '*'
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/@tobilu/qmd /usr/local/lib/node_modules/@tobilu/qmd
RUN ln -s /usr/local/lib/node_modules/@tobilu/qmd/bin/qmd /usr/local/bin/qmd
COPY --from=py /opt/ki /opt/ki
# Optional plugins, e.g. the KI's own users: ki addon install /opt/ki/contrib/users
COPY contrib /opt/ki/contrib
# The BSL add-ons (addons/LICENSE): free for personal use, a license for a company's work
COPY addons /opt/ki/addons
RUN find /opt/ki/contrib -type f \( -path '/opt/ki/contrib/bin/*' -o -name '*.py' -o -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.toml' -o -name '*.sql' -o -name '*.txt' -o -name '*.json' -o -name '*.md' -o -name '*.yml' \) -exec sed -i 's/\r$//' {} + && find /opt/ki/addons -type f \( -path '/opt/ki/addons/bin/*' -o -name '*.py' -o -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.toml' -o -name '*.sql' -o -name '*.txt' -o -name '*.json' -o -name '*.md' -o -name '*.yml' \) -exec sed -i 's/\r$//' {} +
RUN groupadd --gid 10001 ki \
 && useradd --uid 10001 --gid ki --home-dir /home/ki --create-home --shell /usr/sbin/nologin ki \
 && mkdir -p /var/lib/knowledge-index /etc/knowledge-index /run/ki-sandbox /routes \
 && chown ki:ki /var/lib/knowledge-index /etc/knowledge-index /run/ki-sandbox

# Data: /var/lib/knowledge-index (graph, build cache, docs index, qmd models, logs, users).
# Config: /etc/knowledge-index (ki.projects.toml, ki.hubs.txt). qmd keeps its index and its
# collection list in the data folder too, so one volume holds everything a build makes.
ENV PATH=/opt/ki/bin:$PATH \
    XDG_DATA_HOME=/var/lib \
    XDG_CONFIG_HOME=/etc \
    XDG_CACHE_HOME=/var/lib/knowledge-index/cache \
    QMD_CONFIG_DIR=/var/lib/knowledge-index/qmd \
    QMD_FORCE_CPU=1 \
    KI_HTTP_HOST=0.0.0.0 \
    KI_HTTP_PORT=8790 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
VOLUME ["/var/lib/knowledge-index"]
USER ki
WORKDIR /var/lib/knowledge-index
EXPOSE 8790
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD ["python3", "-c", "import os, socket; socket.create_connection(('127.0.0.1', int(os.environ.get('KI_HTTP_PORT', '8790'))), 3)"]
# ki-http refuses to start until KI_SERVER=on and KI_PERMISSION_URL are set (or an access plugin is on).
CMD ["ki-http"]
