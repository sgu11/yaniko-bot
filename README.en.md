<div align="center">

<img src="assets/yaniko-avatar.png" alt="Yaniko Bot transparent avatar" width="176" />

# Yaniko Bot

**Isolated Hermes Runtime · 108-Rule Topic Router · Live Market, Statistics & Map Visuals · Korean-First Discord Assistant**

[한국어](README.md) · [English](README.en.md)

[Capability Map](#capability-map) · [Real Pipeline Outputs](#real-pipeline-outputs) · [Architecture](#architecture) · [Request Routing](#request-routing) · [Isolation Boundaries](#isolation-and-security-boundaries) · [Documentation](#documentation)

</div>

---

**Yaniko Bot** is a self-hosted Korean Discord assistant built around strict runtime isolation and verifiable public-data answers.
A single unified gateway admits traffic across configured servers, channels, forums, and allowlisted DMs; each server runs a dedicated worker with its own curated memory and launches Hermes inside a read-only `network_mode: none` container that reaches LLMs, web search, statistics, and mapping APIs exclusively through a host-owned Unix-socket proxy.

---

## Capability Map

Rendered directly by Yaniko's bundled Pele Mermaid renderer ([`scripts/yaniko/pele/render.mjs`](scripts/yaniko/pele/render.mjs)) with the pinned production font (`NanumGothic`):

<p align="center">
  <img src="assets/example-pele-diagram.png" alt="Yaniko Bot capability mindmap rendered by Pele" width="820" />
</p>

---

## Real Pipeline Outputs

Every example and figure below is generated from actual 2026-12-07 public data and live links using the real pipeline modules, runtime workers, and verified production fonts (`NanumGothic` / `NotoSansCJKjp`) in this repository—not mockups.

### 1. Conversational Market Brief — Korean Market Summary (`market_brief.py` · `market_situation.py`)

For multi-evidence market questions, the host sends a verified quote update first, then follows with a concise two-paragraph `SOUL.md` analysis backed by intraday range, advancing/declining breadth, investor flows, sector strength, and macro quotes.

<p align="center">
  <img src="assets/example-market-chat.png" alt="Actual 2026-12-07 Korean market summary Discord conversation example" width="760" />
</p>

- Avoids repeating the preliminary numbers and focuses on intraday recovery, breadth vs. index divergence, institutional/foreign flows, and macro context.
- Adding `지수만` / `숫자만` / `시세만` skips the LLM entirely and returns only the verified quote block.

### 2. X Post & Image Auto-Translation (`x_post.py` · `image_tasks.py`)

Dropping an X (Twitter) link triggers the host-side isolated X proxy ([`x-search-server.py`](scripts/yaniko/x-search-server.py)) to fetch the post text, quote context, and attached photos, after which [`x_post.py`](scripts/yaniko/x_post.py) and [`image_tasks.py`](scripts/yaniko/image_tasks.py) translate foreign-language comic/image text directly into Korean while preserving the artwork and speech-bubble layout, paired with a casual Yaniko (`~냐`) comment.

<p align="center">
  <img src="assets/example-x-translation-portrait.png" alt="Side-by-side comparison of an X comic and Yaniko's Korean translation" width="800" />
</p>

- Live example source: [`https://x.com/kuronek08881981/status/2129300074467631462`](https://x.com/kuronek08881981/status/2129300074467631462) (original post/image credit: `@kuronek08881981`)
- The worker returned a 1122×1402 translation from a 960×1200 source. Each panel keeps its original aspect ratio.
- Preserves the original tone inside translated image text and post captions while voicing Yaniko's short commentary in her `SOUL.md` (`~냐`) persona.
- Supports targeting a single photo via `/photo/N` or translating up to 4 photos sequentially, as well as translating foreign-language images uploaded directly to Discord.

### 3. Video Summarization — YouTube · Bilibili · Uploaded MP4 (`video_analysis.py`)

Sharing a YouTube or Bilibili link—or uploading an MP4 attachment directly to Discord—routes through [`video_analysis.py`](scripts/yaniko/video_analysis.py) on the host side to summarize plot beats and key details in Korean.

<p align="center">
  <img src="assets/example-video-summary.png" alt="Actual YouTube video summary output" width="760" />
</p>

- Live example source: YouTube trailer ([`watch?v=jd_EHaE1AYQ`](https://www.youtube.com/watch?v=jd_EHaE1AYQ))
- Keeps the Hermes container completely offline (`network_mode: none`) while enforcing size limits and cost accounting on the host proxy boundary.

### 4. Image Generation & Editing (`generated_image.py` · `cpa-image`)

Illustration generation and attachment edits are routed by [`generated_image.py`](scripts/yaniko/generated_image.py) through the host proxy's image route, defaulting to Yaniko's clean flat 2D anime cel style unless another style is specified.

<p align="center">
  <img src="assets/example-image-gen.png" alt="Actual 2D anime cel image generation output" width="760" />
</p>

- Supports both text-to-image generation and attached image edits (in-scene modifications, style shifts, and in-image text replacement).
- Server admins can hot-switch per-server image profiles via `/model` with zero restarts.

### 5. Zero-LLM Instant Quote & Candle Cards (`$BTC`, `$삼성전자 c`, `$금`, `$야간선물`)

> **User**: `$BTC`
>
> **Yaniko**: *(bypasses the LLM completely; [`upbit_crypto.py`](scripts/yaniko/upbit_crypto.py) + [`stock_chart.py`](scripts/yaniko/stock_chart.py) render and attach a candlestick + volume PNG immediately)*

<p align="center">
  <img src="assets/example-crypto-chart.png" alt="Actual Upbit BTC candlestick chart output" width="700" />
</p>

- Supports domestic and global equities (`$삼성전자`, `$AAPL`, `$SOXL y`), curated Korean aliases, daily/weekly/monthly/yearly candles (`c`/`w`/`m`/`y`), commodities/FX/Treasury yields (`$금`, `$유가`, `$환율`, `$미국채10`), KOSPI 200 night futures, and Upbit crypto (`$BTC`, `$ETH`, `$USDT`) on a dedicated fast lane.
- Successful chart summaries stay in RAM for 15 minutes per user to answer immediate follow-ups without polluting long-term memory.

### 6. Time-Series & Public Statistics Charts (`data_chart.py` · `statistical_sources.py`)

> **User**: `@yaniko 최근 1년 달러 환율 추이 차트로 보여주고 흐름 요약해줘`
>
> **Yaniko**: Concise 2-sentence Korean analysis paired with a verified 250-session USD/KRW line chart rendered from Naver Finance · Hana Bank observations.

<p align="center">
  <img src="assets/example-data-chart.png" alt="Actual 1-year USD/KRW line chart output" width="760" />
</p>

- [`data_chart.py`](scripts/yaniko/data_chart.py) validates chronological dates and plots real trading-day intervals directly into a bounded PNG.
- [`statistical_sources.py`](scripts/yaniko/statistical_sources.py) queries eight keyless OECD, World Bank, and OWID indicators with strict unit, period, and coverage checks.

### 7. Automatic Discord Table Rendering (`visualization.py`)

Because Discord does not render Markdown tables reliably, Yaniko automatically compiles comparison tables into crisp Pillow PNGs ([`visualization.py`](scripts/yaniko/visualization.py)) and structured diagrams into Pele PNGs ([`pele/render.mjs`](scripts/yaniko/pele/render.mjs)).

<p align="center">
  <img src="assets/example-table.png" alt="Actual Pillow comparison table output" width="780" />
</p>

---

## Architecture

```mermaid
flowchart LR
    discord["Discord<br/>Channels · Threads · Forums · DMs"] <--> gateway["Unified Gateway<br/>discord-gateway.py"]
    notify["HTTP Notify Ingress<br/>notify-ingress.py<br/>POST /v1/notify"] -->|"Unix Socket<br/>SO_PEERCRED"| gateway

    gateway -->|"Fast Lane<br/>$ticker · /news · /usage"| direct["Direct Parsers & Renderers<br/>stock_chart · naver · upbit"]
    gateway -->|"Per-Server FIFO Queue<br/>108-Rule Topic Router"| worker["Dedicated Server Worker<br/>discord-worker.py"]

    worker -->|"Pinned ARM64 Image<br/>network_mode: none"| hermes["Isolated Hermes Container<br/>discord-turn.py · SOUL.md"]
    hermes -->|"Unix Socket Bridge"| proxy["Host Model & Web Proxy<br/>model-proxy.py"]

    proxy --> upstream["LLMs · Web Broker · X<br/>Charts · Statistics · OSM Maps"]
    voice["Optional XiaoZhi Voice Worker<br/>voice-worker.py"] -->|"Unix Socket"| voiceAgent["Voice Hermes Runtime<br/>voice-agent.py"]
```

- **Unified gateway, isolated workers**: One Discord connection enforces per-server FIFO admission (1 active turn, up to 3 queued, 1 per sender, 120s TTL) while keeping per-server model selection, turn locks, and curated memory separate.
- **Credential separation**: The Hermes container never receives provider keys or cookies. Host `systemd` units inject each secret solely into its owning service via `LoadCredential`.
- **Authenticated notification ingress**: `POST /v1/notify` supports Bearer auth, rate limits, idempotency keys, allowlisted aliases, and both text channels and forum posts.

---

## Request Routing

```mermaid
flowchart TD
    inMsg["Incoming Discord Message"] --> kind{"Classify Trigger"}

    kind -->|"$ticker · /news · /usage · /bench · /model"| fast["Fast Direct Path<br/>Zero LLM Calls · Instant PNG or Summary"]
    kind -->|"Audio Attachment · STT Channel"| stt["Soniox STT<br/>Direct Korean Transcript"]
    kind -->|"X URL · Image Attachment"| media["Media Preprocessing & Translation<br/>Up to 4 X Photos · Normalized JPEG"]
    kind -->|"Mention · Reply · Thread · DM"| router["108-Rule Topic Router<br/>topic_routes.py + topic_facts.py"]

    router -->|"KR / US / Global Market Analysis"| mkt["Optional Verified Quote First<br/>→ Source-Backed Final Analysis"]
    router -->|"Weather · Quakes · Stats · Tech · Travel"| research["Bounded Research Policies<br/>quick · topic · coverage · travel"]
    router -->|"General Chat"| chat["SOUL.md Persona Reply<br/>Single Final Message"]

    mkt --> vis["Visual Selection<br/>Pillow Table · data_chart · Pele · OSM Map"]
    research --> vis
    chat --> deliver["UTF-16 Safe Chunked Delivery<br/>Mentions & Embeds Suppressed"]
    vis --> deliver
```

---

## Isolation and Security Boundaries

| Boundary | Guarantee | Implementation |
| --- | --- | --- |
| Container sandbox | `read_only: true`, `network_mode: none`, `cap_drop: [ALL]`, `no-new-privileges`, `logging: none`, digest-pinned image | [`config/yaniko/compose.yaml`](config/yaniko/compose.yaml) |
| Secret custody | Container sees loopback placeholders only; real keys/cookies stay host-owned under `systemd` `LoadCredential` | [`config/systemd/`](config/systemd/), [`scripts/yaniko/model-proxy.py`](scripts/yaniko/model-proxy.py) |
| Tool surface | `terminal`, `file`, `code_execution`, `browser` disabled; only reviewed bundled plugins and skills are mounted read-only | [`config/yaniko/config.yaml`](config/yaniko/config.yaml), [`scripts/yaniko/verify-isolation.py`](scripts/yaniko/verify-isolation.py) |
| Web & SSRF guards | Public URL/IP validation blocking loopback/RFC1918/CGNAT; rejects KMA error pages, raw PDF payloads, and unhydrated SPA shells | [`config/yaniko/bundled-plugins/web-broker/__init__.py`](config/yaniko/bundled-plugins/web-broker/__init__.py) |
| Persona & evidence | Separates observations from inference, avoids boilerplate disclaimers, cites verified URLs only when requested | [`config/yaniko/SOUL.md`](config/yaniko/SOUL.md) |

---

## Repository Layout

| Path | Purpose |
| --- | --- |
| [`scripts/yaniko/`](scripts/yaniko/) | Unified gateway, relay, workers, model/X proxies, 108-rule topic router, market/chart/stats/map/media/notify/voice modules |
| [`config/yaniko/`](config/yaniko/) | Full 285-line `SOUL.md`, `compose.yaml`, `config.yaml`, 5 bundled plugins, visualization & X skills, model/image profiles, deployment manifest |
| [`config/systemd/`](config/systemd/) | 15 `yaniko-bot-*` `DynamicUser` + `LoadCredential` + socket-activated systemd units |
| [`docs/`](docs/) | Present-tense canonical architecture, feature, persona, and self-hosting guides plus public bot guide |
| [`tests/`](tests/) | 50 unit test modules (424 passing tests) and 41 synthetic E2E scripts |

---

## Local Verification

Run stdlib-only checks directly from the repository root:

```sh
python3 scripts/verify_docs.py
python3 scripts/verify_docs.py --public-tree
python3 scripts/bot-guide.py build
python3 tests/e2e_web_broker.py --source .
```

For the full unit test suite (424 tests), use an isolated Python environment with `aiohttp`, `discord.py`, `Pillow`, `PyYAML`, and GNU Unifont (`unifont.otf`):

```sh
PYTHONPATH=tests python3 -m unittest discover -s tests -p 'test_yaniko*.py'
```

See [Self-hosting](docs/self-hosting.md) for environment variables, credential setup, and deployment boundaries.

---

## Documentation

| Guide | Scope |
| --- | --- |
| [Architecture](docs/architecture.md) | Gateway, admission, workers, container and Unix-socket boundaries |
| [Features](docs/features.md) | Discord commands, market/statistics/weather/X/media/visual contracts and evidence rules |
| [Persona](docs/persona.md) | [`SOUL.md`](config/yaniko/SOUL.md) character voice, Discord formatting, and memory boundaries |
| [Self-hosting](docs/self-hosting.md) | Required environment variables, `LoadCredential` setup, and local verification |
| [Public bot guide](docs/public-bot-guide/guide.md) | Korean guide to applying Yaniko's design in other bots ([HTML view](docs/public-bot-guide/index.html)) |
| [Visual architecture overview](docs/yaniko-architecture.html) | Single-page HTML diagram of Discord routing and memory boundaries |

---

## License

Yaniko Bot is [MIT-licensed](LICENSE). Bundled third-party material retains its own license, including the [whathappened notice](docs/third-party/whathappened-LICENSE.txt) and [`config/yaniko/overrides/LICENSE`](config/yaniko/overrides/LICENSE).
