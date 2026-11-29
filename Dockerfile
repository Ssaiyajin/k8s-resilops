FROM python:3.14-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ src/

RUN useradd --create-home --uid 10001 resilops
USER 10001

CMD ["kopf", "run", "--standalone", "-A", "src/resilops/handlers.py"]