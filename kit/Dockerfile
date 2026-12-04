FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update && apt-get install -y --no-install-recommends \
    flac \
    libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    beets \
    pyacoustid \
    requests \
    Pillow

WORKDIR /app
COPY nntune-validate-flac.py nntune-watch-and-upload.py /app/
RUN chmod +x /app/nntune-validate-flac.py /app/nntune-watch-and-upload.py

ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/nntune-watch-and-upload.py"]
CMD ["--data-dir", "/data", "--beets-config", "/config/beets-config.yaml", "--mode", "prep-only"]
