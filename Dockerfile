FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update && apt-get install -y --no-install-recommends \
    flac libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY container/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kit/nntune-validate-flac.py ./validate_flac.py
COPY container/pipeline.py container/server.py ./
RUN mkdir -m 700 /scratch && chown 10001:10001 /scratch

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DROPBOX_SCRATCH=/scratch DROPBOX_MODE=prep-only
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python3", "/app/server.py"]
