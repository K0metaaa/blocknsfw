FROM python:3.11-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py db.py art.py ./

# база и скачанные модели лежат в /data, его нужно подключить как том
ENV DB_PATH=/data/bot.db HF_HOME=/data/hf PYTHONUNBUFFERED=1
RUN mkdir -p /data

CMD ["python", "bot.py"]
