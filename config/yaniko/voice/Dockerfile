FROM docker.io/library/python@sha256:c0f2c86bffc717a7b42cb53ff6022ff5f51f25f355ef496fca4b06b316e78fcd
WORKDIR /opt/hermes-voice
RUN pip install --no-cache-dir --only-binary=:all: \
      "PyYAML>=6.0,<7" \
      "Pillow>=11.0,<13"
COPY scripts/yaniko/voice-worker.py scripts/yaniko/voice-agent.py scripts/yaniko/voice_finance.py scripts/yaniko/voice_weather.py /opt/hermes-voice/
COPY scripts/yaniko/naver_stock.py scripts/yaniko/naver_market.py scripts/yaniko/market_brief.py scripts/yaniko/upbit_crypto.py scripts/yaniko/weather_hazards.py scripts/yaniko/earthquake.py scripts/yaniko/prompt_modules.py scripts/yaniko/topic_routes.py /opt/hermes-voice/
COPY config/yaniko/bundled-plugins/web-broker/__init__.py /opt/hermes-voice/web_broker.py
COPY scripts/yaniko/yaniko_runtime /opt/hermes-voice/yaniko_runtime/
COPY config/yaniko/voice/SOUL.md config/yaniko/voice/config.yaml /opt/hermes-voice/
ARG SOURCE_REVISION=unknown
LABEL com.centurylinklabs.watchtower.enable="false" \
      yaniko.runtime="yaniko-python-lightweight-voice" \
      org.opencontainers.image.revision="${SOURCE_REVISION}"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 TZ=Asia/Seoul
USER 1000:1000
ENTRYPOINT ["/usr/local/bin/python", "/opt/hermes-voice/voice-worker.py"]
