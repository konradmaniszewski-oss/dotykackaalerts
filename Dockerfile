FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data INTERWAL_SEKUND=60 TZ=Europe/Warsaw
WORKDIR /app
COPY alerty.py .
RUN groupadd --system --gid 10001 alerty \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin alerty \
    && install -d -o 10001 -g 10001 -m 0750 /data

USER 10001:10001
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=180s --retries=3 CMD python -c "import os,time; p=os.environ.get('DATA_DIR','/data')+'/heartbeat'; assert time.time()-os.path.getmtime(p)<max(300,int(os.environ.get('INTERWAL_SEKUND','60'))*4)"
CMD ["python", "alerty.py"]
