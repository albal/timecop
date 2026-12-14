FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY timecop.py .

RUN useradd --system --uid 10001 timecop \
    && mkdir -p /config /data && chmod 0777 /data
USER timecop
VOLUME ["/data"]

ENTRYPOINT ["python", "/app/timecop.py"]
