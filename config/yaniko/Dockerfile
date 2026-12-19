FROM docker.io/library/python@sha256:94f81d83e0b4004eac3b36d9895112740bd9d5524a2981fe6fb7b3e4324f7170
ARG SOURCE_REVISION=unknown
LABEL com.centurylinklabs.watchtower.enable="false" \
      yaniko.owner="yaniko" \
      yaniko.runtime="yaniko-python-lightweight" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"
RUN pip install --no-cache-dir --only-binary=:all: \
      "PyYAML>=6.0,<7" \
      "Pillow>=11.0,<13"
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONNOUSERSITE=1 \
    TZ=Asia/Seoul
WORKDIR /workspace
USER 10000:10000
ENTRYPOINT ["/usr/local/bin/python", "/opt/yaniko-bot/socket-bridge.py"]
