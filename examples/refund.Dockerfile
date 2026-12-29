# The refund demo starts its own PostgreSQL, so the image needs both the server and Python.
FROM postgres:17
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
ENV UV_PYTHON_INSTALL_DIR=/opt/python PATH="/app/.venv/bin:/usr/lib/postgresql/17/bin:$PATH"
COPY pyproject.toml uv.lock README.md ./
COPY src src
RUN uv sync --locked --no-dev --python 3.13 --managed-python
COPY examples examples
USER postgres
ENTRYPOINT ["python", "examples/refund_demo.py"]
