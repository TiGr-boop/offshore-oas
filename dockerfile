
FROM python:3.12-slim

# uv aus dem offiziellen Image übernehmen
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /workspace

# Virtuelle Python-Umgebung außerhalb des Projektverzeichnisses
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Abhängigkeiten installieren
COPY pyproject.toml uv.lock ./

RUN uv sync --frozen --no-install-project

# Arbeitsverzeichnis für das Projekt
WORKDIR /workspace

CMD ["bash"]
