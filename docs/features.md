# Features

## Discord commands

| Command | Result |
| --- | --- |
| `/help` | Available features and invocation rules |
| `/status` | Selected conversation, image and video capabilities |
| `/model` | Current models. Designated admins can change conversation or image profiles for the server. |
| `/usage` | Discord-attributed model usage and available KRW estimates. Unpriced routes stay explicitly unpriced. |
| `/news <query>` | Up to five recent Google News headlines. Ask separately for source-body research. |
| `/peer <question>` | Bounded exchange with a configured bot. `/peer 소개` requests an introduction and `/peer 취소` ends the exchange. |
| `/bench` | Stored results via `bot`, `ocr`, `fast` or `gemini`. The command makes no model call. |
| `$ticker` | Direct price or historical chart from a supported symbol or alias. Exact aliases precede autocomplete. |

See the [capability registry](../scripts/yaniko/capabilities.py) for command forms and the [relay](../scripts/yaniko/discord-relay.py) for admission rules.

## Data and media contracts

| Area | Contract |
| --- | --- |
| [Topic routing](../scripts/yaniko/topic_routes.py) | 108 rules attach source priorities, evidence requirements, and bounded workflows. Exact standalone public-fact queries can run directly. Ambiguous or failed lookups fall back to research without treating missing data as evidence. |
| [Market](../scripts/yaniko/market_brief.py), [stocks and night futures](../scripts/yaniko/naver_stock.py) | Keep cash closes, premarket, aftermarket, and futures distinct. Recover the two completed daily observations when Naver PREOPEN resets cash changes. Attribute moves only after matching publisher evidence with the session and price chronology. |
| [Crypto](../scripts/yaniko/upbit_crypto.py), [oil](../scripts/yaniko/knoc_oil.py) | Report price, currency or unit, source, and observation time for each verified quote. Keep partial results explicit. |
| [Public statistics](../scripts/yaniko/statistical_sources.py) | Use registered series and validate period, unit, provenance, and coverage. OECD CPI accepts blank or zero `UNIT_MULT`. Reject unsupported scaling and duplicate periods, and sort valid observations before rendering. |
| [Weather](../scripts/yaniko/weather_hazards.py), [earthquakes](../scripts/yaniko/earthquake.py) | Use official observations and warnings first. Distinguish forecast validity, observation time, event time, and update time. Reject known KMA service-error bodies even when HTTP returns 200. Treat social posts as leads. |
| [X](../scripts/yaniko/x_post.py) | Validate post identity and citation URLs. A linked post can supply up to four photos. Translate in order, or select a single photo with `/photo/N`. |
| [Images](../scripts/yaniko/image_tasks.py), [video](../scripts/yaniko/video_analysis.py), [STT](../scripts/yaniko/voice_stt.py) | Separate image analysis, translation, editing and generation. Validate media type, size and model receipts. Image edits request provider sizing (`auto`) to preserve the input aspect ratio. New images request 1024×1024. Supported videos can be analyzed and summarized. Video generation is disabled. Voice messages use Soniox when configured. |
| [Charts](../scripts/yaniko/chart_tools.py), [Pele and tables](../scripts/yaniko/visualization.py), [maps](../scripts/yaniko/map_visualization.py) | Render PNGs from validated data or structured inputs. Preserve labels, units, and attribution. Geocode named locations and use route geometry for a route map. |

## Delivery and evidence

- Ordinary replies send the completed response. Exact-format and peer turns
  keep final-only delivery. Eligible market analysis can send one verified
  quote update before the final analysis. Configured research commentary is
  gated separately.
- Preserve paragraph and fenced-code boundaries. Split Discord text by UTF-16
  size so a message never exceeds the platform limit.
- Validate source URLs, provenance, and response content before citing a source
  or attaching its media. Preserve conflicting evidence and disclose meaningful
  gaps. Apply the link style in the [persona contract](persona.md).
