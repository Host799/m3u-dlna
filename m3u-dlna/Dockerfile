FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    STATE_FILE=/data/stations.json

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py media.py dlna.py discovery.py catalog.py hls.py podcasts.py settings.py healthcheck.py ./
COPY templates ./templates

FROM base AS tests
COPY tests ./tests
RUN PORT=18080 LOCAL_IP=127.0.0.1 STATE_FILE=/tmp/build-stations.json python -m unittest discover -s tests -v \
    && touch /tmp/tests-passed

FROM base AS service
COPY --from=tests /tmp/tests-passed /app/.tests-passed
RUN mkdir -p /data
VOLUME ["/data"]
CMD ["python", "media.py"]
