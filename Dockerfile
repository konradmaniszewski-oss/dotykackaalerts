FROM python:3.15-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data INTERWAL_SEKUND=60 TZ=Europe/Warsaw
WORKDIR /app
COPY alerty.py .
RUN mkdir -p /data
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=180s --retries=3 CMD python -c "import os,time; p=os.environ.get('DATA_DIR','/data')+'/heartbeat'; assert time.time()-os.path.getmtime(p)<max(300,int(os.environ.get('INTERWAL_SEKUND','60'))*4)"
CMD ["python", "alerty.py"]
