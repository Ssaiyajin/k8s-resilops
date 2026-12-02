FROM python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && pip uninstall -y pip setuptools wheel
COPY src/ src/

RUN useradd --no-create-home --uid 10001 resilops
USER 10001

CMD ["kopf", "run", "--standalone", "--namespace", "default", "--liveness=http://0.0.0.0:8080/healthz", "src/resilops/handlers.py"]