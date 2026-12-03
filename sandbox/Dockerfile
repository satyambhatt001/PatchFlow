# Runner image for the test sandbox. Each test run starts a fresh container from this
# image with no network, capped CPU/memory/pids, all capabilities dropped, and only the
# checkout mounted at /work.
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git build-essential \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest

WORKDIR /work
