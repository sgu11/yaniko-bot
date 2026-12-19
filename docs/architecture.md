# Architecture

```mermaid
flowchart LR
    discord[Discord] <--> gateway[Unified gateway]
    notify[HTTP notify ingress] -->|Unix socket| gateway
    gateway -->|Per-server admission| worker[Server worker]
    worker --> runtime[Isolated lightweight Python container]
    runtime -->|Unix socket| proxy[Host model proxy]
    proxy --> upstream[Models, web broker, public providers]
    gateway --> direct[Direct public lookups and rendering]
    voice[Optional XiaoZhi voice worker] --> voiceRuntime[Lightweight voice runtime]
```

| Boundary | Contract |
| --- | --- |
| [Gateway and relay](../scripts/yaniko/discord-gateway.py) | One Discord connection routes configured channels and allowlisted DMs. A server shares one model turn slot and a bounded FIFO queue across its channels. Fast commands have separate admission limits. Each channel or thread keeps its own recent context. |
| [Worker](../scripts/yaniko/discord-worker.py) | A Unix socket admits requests to the server's resident runner. Each worker has its own turn lock, model selection, and curated memory. A DM route requires a dedicated worker stack. |
| [Runtime container and model proxy](../config/yaniko/compose.yaml) | A digest-pinned Python 3.12 read-only, non-root container runs [`yaniko_runtime`](../scripts/yaniko/yaniko_runtime/) without general network access. The [host proxy](../scripts/yaniko/model-proxy.py) serves fixed model and tool routes over a Unix socket and owns upstream credentials. |
| [Plugins and skills](../config/yaniko/config.yaml) | Reviewed bundled plugins and skills define the available tool surface. The [web broker](self-hosting.md#runtime-setup) uses SearXNG for search and Firecrawl for extraction. The native provider can supplement searches through LiteLLM DeepSeek and fall back to Exa on eligible failures. Capability descriptions track the effective runtime tools. |
| [Visualization](../scripts/yaniko/visualization.py) | Pillow renders tables, charts, and operator cards. Pele renders diagrams and structured charts. The [map adapter](../scripts/yaniko/map_visualization.py) uses OpenStreetMap, Nominatim and OSRM with bounded requests and attribution. |
| [Notify ingress](../scripts/yaniko/notify-ingress.py) | Authenticated `POST /v1/notify` accepts plain text and an optional idempotency key. Configured target aliases map to channels or forums. Forum posts require a title. The [gateway sink](../scripts/yaniko/discord_notify.py) revalidates the destination before delivery. |
| [Voice worker](../config/yaniko/voice/README.md) | XiaoZhi calls a separate serial voice worker over a Unix socket. It can return a single spoken answer or a staged response and keeps a short, device-scoped history in RAM. |

The relay starts the processing reaction alongside request handling. It reuses a reply parent from the current Discord payload only after matching its message and channel IDs. Market and stock research can proceed while Discord acknowledges the preliminary quote. Final delivery waits for the outcome of that send.

In worker metrics, `tool_ms` sums completed calls. `tool_wall_ms` counts elapsed time with at least one active tool, counting overlapping calls once. The relay measures time to the first reply separately in `first_reply_ms`.

The [Discord self-description and flowchart](../scripts/yaniko/prompt_modules.py) are scoped to questions about Yaniko. Keep them aligned with the [turn policy](../scripts/yaniko/discord-turn.py) and [proxy](../scripts/yaniko/model-proxy.py). Eligible DeepSeek turns can overlap initial search with query expansion. The [web broker](../config/yaniko/bundled-plugins/web-broker/__init__.py) selects Jev or Gemini Decision 2 for one relevance and sufficiency check. The worker can flag a cross-check without passing the original question or history to the host. The proxy validates the returned model against the selected ID and meters that model. A focused follow-up can use the same sender’s immediately preceding architecture question. General architecture questions (including `현재 봇 파이프라인 설명해봐`) skip speculative prefetch and receive a server-rendered overview unless the user requests a different format.

The [visual overview](yaniko-architecture.html) shows the Discord routing and memory boundaries. [Self-hosting](self-hosting.md) covers setup and verification.
