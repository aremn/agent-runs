FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --extra rollout --no-install-project
COPY alembic.ini ./
COPY migrations migrations
COPY src src
COPY examples examples
RUN uv sync --locked --no-dev --extra rollout --no-editable
ENV PATH="/app/.venv/bin:$PATH"
USER nobody
CMD ["uvicorn", "agent_runs.api:app", "--host", "0.0.0.0", "--port", "8000"]
