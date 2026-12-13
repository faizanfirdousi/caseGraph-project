FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CASEGRAPH_BACKEND=kuzu \
    CASEGRAPH_WORKSPACE_DIR=/app/data/workspace_fictional \
    CASEGRAPH_MANIFEST=/app/data/incident/manifest.json

COPY pyproject.toml README.md ./
COPY src ./src
COPY app ./app
COPY data/incident ./data/incident

RUN pip install --no-cache-dir -e .

EXPOSE 8000

CMD ["uvicorn", "casegraph.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

