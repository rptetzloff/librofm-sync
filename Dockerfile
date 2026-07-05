FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY librofm_sync.py .

# Default media mount point
VOLUME ["/media"]

ENV PYTHONUNBUFFERED=1

CMD ["python", "librofm_sync.py"]
