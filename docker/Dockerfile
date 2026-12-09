# Multi-stage build: fetch the latest schema artifacts, install the latest
# interface and extractor releases in a virtual environment, then run the
# interface with Gunicorn as a non-root user.

# Stage 1: Fetch Schema Artifacts
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS schema-fetcher

RUN apt-get update && apt-get install -y --no-install-recommends curl jq tar ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

WORKDIR /tmp

RUN curl -fsSL -o artifacts.tar.gz \
    "https://github.com/CCPBioSim/biosim-schema/releases/latest/download/biosim-schema-artifacts.tar.gz" && \
    mkdir -p /opt/biosim-schema && \
    tar -xzf artifacts.tar.gz -C /opt/biosim-schema


# Stage 2: Build Python dependencies
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS builder

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    python3-venv \
    python3-dev \
    build-essential \
    libgomp1 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create virtual environment
RUN python3 -m venv /venv

# Activate venv and install dependencies
ENV PATH="/venv/bin:$PATH"

WORKDIR /app

# ensure latest version of biosimdb-interface is installed in container
RUN TAG=$(python3 -c "from urllib.request import urlopen; u = urlopen('https://github.com/CCPBioSim/biosimdb-interface/releases/latest').geturl(); prefix = 'https://github.com/CCPBioSim/biosimdb-interface/releases/tag/'; assert u.startswith(prefix), f'Unexpected release URL: {u}'; print(u[len(prefix):])") && \
    pip install --no-cache-dir "https://github.com/CCPBioSim/biosimdb-interface/archive/refs/tags/${TAG}.tar.gz"

# ensure latest version of biosim-extractor is installed in container
RUN TAG=$(python3 -c "from urllib.request import urlopen; u = urlopen('https://github.com/CCPBioSim/biosim-extractor/releases/latest').geturl(); prefix = 'https://github.com/CCPBioSim/biosim-extractor/releases/tag/'; assert u.startswith(prefix), f'Unexpected release URL: {u}'; print(u[len(prefix):])") && \
    pip install --no-cache-dir --upgrade "https://github.com/CCPBioSim/biosim-extractor/archive/refs/tags/${TAG}.tar.gz"

# Stage 3: Runtime
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

ARG PORT=5002

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    libgomp1 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 10001 biosim && \
    useradd \
      --uid 10001 \
      --gid biosim \
      --create-home \
      --shell /usr/sbin/nologin \
      biosim

WORKDIR /app
RUN chown biosim:biosim /app

# Copy the pre-built virtual environment from the builder stage
COPY --from=builder --chown=biosim:biosim /venv /venv

# Copy schema artifacts from the fetcher stage
COPY --from=schema-fetcher --chown=biosim:biosim /opt/biosim-schema /opt/biosim-schema

# Set PATH to include the virtual environment's bin directory
ENV PATH="/venv/bin:$PATH"

USER biosim

ENV PORT=${PORT} \
    FLASK_APP=biosimdb_interface \
    PYSTOW_HOME=/app/.pystow \
    WEBFORM_SCHEMA_PATH=/opt/biosim-schema/project/schema_webformfields.json \
    ENGINE_MAPPING_SCHEMA_PATH=/opt/biosim-schema/project/schema_enginemappings.json \
    BIOSIM_SCHEMA_PATH=/opt/biosim-schema/biosim_schema/schema/biosim_schema.yaml

EXPOSE ${PORT}

CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:$PORT --worker-class gthread --workers 2 --threads 4 --timeout 0 'biosimdb_interface:create_app()'"]

# CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:$PORT --worker-class gthread --workers 2 --threads 4 --timeout 0 --log-level debug --access-logfile - --error-logfile - --capture-output 'biosimdb_interface:create_app()'"]
