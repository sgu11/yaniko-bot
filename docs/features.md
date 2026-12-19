# Features

## Discord commands

| Command | Result |
| --- | --- |
| `/help` | Available features and invocation rules |
| `/status` | Selected conversation, image and video capabilities |
| `/model` | Show the active models. Designated admins can select `/model deepseek`, `/model deepseek fast`, `/model astra`, `/model ember` (paid Muse Ember 1.1) or `/model helium` for conversation. Image generation has independent choices `/model flare`, `/model sunburst` and `/model banana`. |
| `/usage` | Discord-attributed model usage and available KRW estimates. Unpriced routes stay explicitly unpriced. |
| `/news <query>` | Up to five recent Google News headlines. Ask separately for source-body research. |
| `/peer <question>` | Bounded exchange with a configured bot. `/peer 소개` requests an introduction and `/peer 취소` ends the exchange. |
| `/bench` | Stored results via `bot`, `ocr`, `fast` or `gemini`. `bot` shows the 48-task v2 suite. The command makes no model call. |
| `$ticker` | Direct price or historical chart from a supported symbol or alias. Exact aliases precede autocomplete. |

See the [capability registry](../scripts/yaniko/capabilities.py) for command forms and the [relay](../scripts/yaniko/discord-relay.py) for admission rules.

Mention Yaniko in a reply to a captioned photo to ask about both the text
and the image. A question such as “왜 그런 거야?” needs no image keyword.
The relay takes up to two supported photos from the immediate same-channel
parent. A new attachment, a linked source or a caption-only request takes
precedence. A bare mention on a captioned photo asks for a reaction.

See the [benchmark results](../README.en.md#benchmark-results) for the
48-task conversation comparison and the separate Fast timing runs.
The [stored aggregates](../scripts/yaniko/benchmark_data.py) also include
historical OCR and Gemini comparisons.

During maintenance the connected gateway acknowledges addressed questions and
saves only Discord message and channel IDs, worker stack and enqueue time.
On resume or restart it fetches and revalidates the originals in Discord order
before ordinary history recovery. Each stack holds up to 32 for 24 hours.
Deleted, edited, inaccessible or already answered messages are skipped.
Commands, voice requests and unaddressed follow-up candidates are excluded.
While disconnected, ordinary channel catch-up still applies.

A retry can recover the last text request for the same sender and channel
for 15 minutes, even if the answer failed. A new question or acknowledgement
does not inherit a failed search just because it is short. Explicit replies
take precedence. The relay passes a separate research policy to the worker.
Price and performance comparisons receive an extended budget from the first
round. Replies lead with the decision and its key condition. Ordinary chat
includes source links only on request.

Requests to gather independent hands-on reviews get an extended research
budget. The answer should identify new observations and count translations
and reposts of one account only once. Calculations restricted to supplied
values skip automatic research. Yaniko can improvise everyday scenes and
continue a fictional exchange. Episode references and real shared memories
require evidence. Keep evaluation examples out of model inputs.

Research turns prioritize reading verified candidate URLs. When a candidate is
still unread near the iteration limit, a bounded research turn can reserve one
additional iteration while time remains for the final answer. A reply that
contains internal tool markup can be regenerated once using captured evidence.
Quick searches can preview up to two distinct URLs per turn. If an excerpt
omits a condition, the model can still request the page. A matching complete
Firecrawl result can satisfy the same fast read within that turn. A short or
truncated preview leaves the full read available. Recovery keeps whole
records and prefers extracted text over search snippets.

DeepSeek can prefetch evidence before the first answer call for short public
research requests. A quick turn needs a public lookup cue to trigger prefetch.
The worker derives a search seed from the current question.
For longer or specialized queries the host starts a bounded non-thinking
DeepSeek Flash planner alongside lexical search, then merges up to two extra
result lists by reciprocal rank. No conversation history is sent to the planner.
Explicit links, contextual replies, specialist tools and visual requests keep
their regular tool flow. Urgency and symptom markers skip review.

The host reviews up to two public excerpts once per eligible turn. Jev handles
ordinary lookups. Gemini Decision 2 handles extended research and questions
with comparisons, exceptions, multiple conditions or sources. The worker can
flag the need for a cross-check when a search term is shorter than the question.
Page text never selects a model. Queries matching the private-input filter
stay on Jev, which advertises zero data retention. Gemini Decision 2 does
not advertise that guarantee.

The selected judge has 1.8 seconds. A sufficiency score below 0.5 or no page
with relevance of at least 0.5 can trigger one supplementary lookup.
DeepSeek can answer from the excerpts without tools once the evidence is
sufficient or a new excerpt fills a gap. A timeout, a mismatched model or
an unresolved gap keeps the excerpts and the normal tools available.
Planner and judge calls share the provider budget and have separate usage
records. Astra keeps its model-led research with review on eligible searches.
Ember keeps its own tool loop. Quick Astra and JSON-only DeepSeek skip review.
For explicit JSON-only requests the worker removes a single wrapping code
fence around a parseable object or array, preserving the payload.

## Data and media contracts

| Area | Contract |
| --- | --- |
| [Topic routing](../scripts/yaniko/topic_routes.py) | 108 rules attach source priorities, evidence requirements, and bounded workflows. Exact standalone public-fact queries can run directly. Ambiguous or failed lookups fall back to research without treating missing data as evidence. |
| [Market](../scripts/yaniko/market_brief.py), [stocks and night futures](../scripts/yaniko/naver_stock.py) | Keep cash closes, premarket, aftermarket, and futures distinct. Recover the two completed daily observations when Naver PREOPEN resets cash changes. Attribute moves only after matching publisher evidence with the session and price chronology. |
| [Crypto](../scripts/yaniko/upbit_crypto.py), [oil](../scripts/yaniko/knoc_oil.py) | Report price, currency or unit, source, and observation time for each verified quote. Keep partial results explicit. |
| [Public statistics](../scripts/yaniko/statistical_sources.py) | Use registered series and validate period, unit, provenance, and coverage. OECD CPI accepts blank or zero `UNIT_MULT`. Reject unsupported scaling and duplicate periods, and sort valid observations before rendering. |
| [Weather](../scripts/yaniko/weather_hazards.py), [earthquakes](../scripts/yaniko/earthquake.py) | Use official observations and warnings first. Distinguish forecast validity, observation time, event time, and update time. Reject known KMA service-error bodies even when HTTP returns 200. Treat social posts as leads. |
| [X](../scripts/yaniko/x_post.py) | Validate post identity and citation URLs. A linked post can supply up to four photos. Translate in order, or select a single photo with `/photo/N`. |
| [Images](../scripts/yaniko/image_tasks.py), [video](../scripts/yaniko/video_analysis.py), [STT](../scripts/yaniko/voice_stt.py) | Separate image analysis, translation, editing and generation. Validate media type, size and model receipts. The image model follows the requested style or chooses one from the scene description. Generation prompts target unintended grain, dithering, grid artifacts, extra limbs, reversed joints and extra fingers while preserving intentional designs. Image edits let the provider size the output from the source. New images request square 1K output. Supported videos can be analyzed and summarized. Video generation is disabled. Voice messages use Soniox when configured. |
| [Charts](../scripts/yaniko/chart_tools.py), [Pele and tables](../scripts/yaniko/visualization.py), [maps](../scripts/yaniko/map_visualization.py) | Render PNGs from validated data or structured inputs. Preserve labels, units, and attribution. Geocode named locations and use route geometry for a route map. |

## Delivery and evidence

- On a retryable failure, including explicit `insufficient_quota` inside an
  HTTP 200 Responses result, Astra can retry once with paid Muse Ember 1.1.
  DeepSeek and Ember use Luna for recovery. The proxy retains the original
  attachments and leaves the server selection unchanged. Failed attempts
  without usage remain unknown.
- Ordinary replies send the completed response. Exact-format and peer turns
  keep final-only delivery. Eligible market analysis can send one verified
  quote update before the final analysis. Configured research commentary is
  gated separately.
- Preserve paragraph and fenced-code boundaries. Split Discord text by UTF-16
  size so a message never exceeds the platform limit.
- Validate source URLs, provenance, and response content before citing a source
  or attaching its media. Preserve conflicting evidence and disclose meaningful
  gaps. Apply the link style in the [persona contract](persona.md).
