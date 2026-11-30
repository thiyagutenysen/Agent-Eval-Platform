# one image for everything: the fake shop, the eval api and the test runner
FROM python:3.13-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# dependencies first, so a code change doesn't reinstall everything
COPY pyproject.toml README.md ./
COPY agenteval/__init__.py agenteval/__init__.py
RUN pip install -e ".[dev]"

COPY . .

EXPOSE 8000 8001
CMD ["python", "-m", "agenteval", "store", "--host", "0.0.0.0", "--port", "8001"]
