# Architecture

```mermaid
flowchart LR
    discord[Discord] <--> gateway[Unified gateway]
    notify[HTTP notify ingress] -->|Unix socket| gateway
    gateway -->|Per-server admission| worker[Server worker]
    worker --> hermes[Isolated Hermes container]
    hermes -->|Unix socket| proxy[Host model proxy]
    proxy --> upstream[Models, web broker, public providers]
    gateway --> direct[Direct public lookups and rendering]
    voice[Optional XiaoZhi voice worker] --> voiceRuntime[Voice Hermes runtime]
```

| Boundary | Contract |
| --- | --- |
| [Gateway and relay](../scripts/yaniko/discord-gateway.py) | One Discord connection routes configured channels and allowlisted DMs. A server shares one model turn slot and a bounded FIFO queue across its channels. Fast commands have separate admission limits. Each channel or thread keeps its own recent context. |
| [Worker](../scripts/yaniko/discord-worker.py) | A Unix socket admits requests to the server's resident Hermes runner. Each worker has its own turn lock, model selection, and curated memory. A DM route requires a dedicated worker stack. |
| [Hermes and model proxy](../config/yaniko/compose.yaml) | A pinned, read-only, non-root container runs without general network access. The [host proxy](../scripts/yaniko/model-proxy.py) serves fixed model and tool routes over a Unix socket and owns upstream credentials. |
| [Plugins and skills](../config/yaniko/config.yaml) | Reviewed bundled plugins and skills define the available tool surface. Web search and extraction use the web broker with bounded Exa fallback. Capability descriptions track the effective runtime tools. |
| [Visualization](../scripts/yaniko/visualization.py) | Pillow renders tables, charts, and operator cards. Pele renders diagrams and structured charts. The [map adapter](../scripts/yaniko/map_visualization.py) uses OpenStreetMap, Nominatim and OSRM with bounded requests and attribution. |
| [Notify ingress](../scripts/yaniko/notify-ingress.py) | Authenticated `POST /v1/notify` accepts plain text and an optional idempotency key. Configured target aliases map to channels or forums. Forum posts require a title. The [gateway sink](../scripts/yaniko/discord_notify.py) revalidates the destination before delivery. |
| [Voice worker](../config/yaniko/voice/README.md) | XiaoZhi calls a separate serial voice worker over a Unix socket. It can return a single spoken answer or a staged response and keeps a short, device-scoped history in RAM. |

The [visual overview](yaniko-architecture.html) shows the Discord routing and memory boundaries. [Self-hosting](self-hosting.md) covers setup and verification.
