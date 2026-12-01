FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y pip setuptools wheel
COPY src/ src/

RUN useradd --create-home --uid 10001 resilops
USER 10001

CMD ["kopf", "run", "--standalone", "-A", "--liveness=http://0.0.0.0:8080/healthz", "src/resilops/handlers.py"]