FROM docker.io/nousresearch/hermes-agent@sha256:a04cf256fecbb24add4db2ae1840d6b65cf37b8dc9b9c290b0cde516e44e67fa
WORKDIR /opt/hermes
COPY scripts/yaniko/voice-worker.py scripts/yaniko/voice-agent.py scripts/yaniko/voice_finance.py scripts/yaniko/voice_weather.py /opt/hermes-voice/
COPY scripts/yaniko/naver_stock.py scripts/yaniko/naver_market.py scripts/yaniko/market_brief.py scripts/yaniko/upbit_crypto.py scripts/yaniko/weather_hazards.py scripts/yaniko/earthquake.py scripts/yaniko/prompt_modules.py scripts/yaniko/topic_routes.py /opt/hermes-voice/
COPY config/yaniko/bundled-plugins/web-broker/__init__.py /opt/hermes-voice/web_broker.py
COPY config/yaniko/voice/SOUL.md config/yaniko/voice/config.yaml config/yaniko/overrides/keyless_mcp.py /opt/hermes-voice/
ARG SOURCE_REVISION
LABEL org.opencontainers.image.revision=${SOURCE_REVISION}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 TZ=Asia/Seoul
USER 1000:1000
ENTRYPOINT ["/opt/hermes/.venv/bin/python", "/opt/hermes-voice/voice-worker.py"]
