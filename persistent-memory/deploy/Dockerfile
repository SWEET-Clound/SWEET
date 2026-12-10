FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
ARG MEMORY_CONTEXT_TOKEN_ENCODING=""
ENV TIKTOKEN_CACHE_DIR=/app/tokenizer-cache
RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    if [ -n "$MEMORY_CONTEXT_TOKEN_ENCODING" ]; then \
      pip install --timeout 60 '.[tokenizer,otel]' && \
      python -c 'import os; from memory_system.retrieval import build_token_counter; build_token_counter(os.environ["MEMORY_CONTEXT_TOKEN_ENCODING"])' && \
      chmod -R a+rX "$TIKTOKEN_CACHE_DIR"; \
    else \
      pip install --timeout 60 '.[otel]'; \
    fi
ENV MEMORY_CONTEXT_TOKEN_ENCODING=${MEMORY_CONTEXT_TOKEN_ENCODING}

USER 65532:65532
EXPOSE 8080
CMD ["memory-api"]

