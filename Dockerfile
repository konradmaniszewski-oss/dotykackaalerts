FROM python:3.12-alpine

RUN apk upgrade --no-cache && apk add --no-cache tzdata

ENV PYTHONUNBUFFERED=1 DATA_DIR=/data INTERWAL_SEKUND=60 TZ=Europe/Warsaw

WORKDIR /app
COPY --chmod=0644 alerty.py .

RUN addgroup -S -g 10001 alerty \
    && adduser -S -D -H -u 10001 -G alerty alerty \
    && install -d -o 10001 -g 10001 -m 0750 /data

USER 10001:10001
VOLUME ["/data"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=180s --retries=3 CMD python -c "import os,time; p=os.environ.get('DATA_DIR','/data')+'/heartbeat'; assert time.time()-os.path.getmtime(p)<max(300,int(os.environ.get('INTERWAL_SEKUND','60'))*4)"

CMD ["python", "alerty.py"]
