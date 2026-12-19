# Debian trixie ships OpenSSL >= 3.5, so Python's default TLS context offers the hybrid
# post-quantum group X25519MLKEM768 first and keeps classic X25519 as the fallback.
FROM python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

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

FROM runtime AS pqc-test
COPY tests/pqc_tls_test.py /tmp/pqc_tls_test.py
RUN python3 -I /tmp/pqc_tls_test.py

FROM runtime AS cover-test
COPY tests/fixture/sitecustomize.py /app/provider_fixture.py
COPY container/submission.py tests/submission_test.py /app/
RUN HOME=/tmp BEETSDIR=/tmp python3 -I /app/submission_test.py
COPY tests/cover_test.py /tmp/cover_test.py
RUN python3 -I /tmp/cover_test.py

FROM runtime
