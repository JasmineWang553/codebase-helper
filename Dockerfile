FROM python:3.14-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY codebase_helper ./codebase_helper
RUN useradd --create-home --uid 1000 app && mkdir /data && chown app:app /data
# Listen inside the container. The setup command lets in only this computer.
ENV DATA_DIR=/data WEB_HOST=0.0.0.0 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER app
ENTRYPOINT ["python", "-m", "codebase_helper"]
