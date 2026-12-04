FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGENT_API_HOST=0.0.0.0 \
    AGENT_API_PORT=8100

WORKDIR /app

COPY pyproject.toml ./
RUN mkdir -p src/wms_agent && touch src/wms_agent/__init__.py \
    && pip install --no-cache-dir . \
    && rm -rf src

COPY src ./src
RUN pip install --no-cache-dir --no-deps .

RUN useradd --create-home --shell /bin/bash appuser
USER appuser

EXPOSE 8100
CMD ["wms-agent-api"]