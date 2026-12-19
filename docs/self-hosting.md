# Self-hosting

## Runtime setup

1. Provision the Linux ARM64 boundary for the locally built [lightweight runtime Compose service](../config/yaniko/compose.yaml) ([Dockerfile](../config/yaniko/Dockerfile)), rootless Docker, and [systemd units](../config/systemd/). The reviewed runtime installers pin Python and dependency versions. Use a separate environment for source tests.
2. Install reviewed artifacts using the [deployment manifest](../config/yaniko/deployment-files.json). Put the runtime data and writable worker state on host-owned storage. Keep the empty env mount and read-only bundled plugin view intact.
3. Invite the Discord bot with the channel permissions required by the enabled features. Configure the gateway's Discord route credentials, per-server workers, and model and image profiles. Configure approved notification aliases if ingress is enabled. [Notification target format](../config/yaniko/notify-targets.example.json).
4. Set the host-side endpoint variables below and load credentials via systemd. Start the socket-activated services and then the gateway. Verify readiness, worker isolation, and representative requests with a stubbed Discord send before enabling traffic.

| Environment variable | Use |
| --- | --- |
| `YANIKO_LITELLM_HOST` | Approved LiteLLM model and image endpoint host |
| `YANIKO_CPA_HOST` | Approved CPA endpoint host for direct CPA capabilities |
| `YANIKO_WEB_HOST` | Web broker host for SearXNG and Firecrawl |
| `YANIKO_NOTIFY_BIND` | Notification listen address. Loopback is the default. `HERMES_NOTIFY_BIND` is the legacy setting. |
| `YANIKO_GIT_REMOTE` | Canonical Git origin URL for profile changes |
| `YANIKO_DEPLOY_HOST` | Expected hostname for live profile operations and guarded installers |
| `YANIKO_MODEL_ADMIN_ID` | Discord user ID allowed to change server model/image profiles and delete notes (`0` disables admin changes) |
| `YANIKO_STT_CHANNEL_ID` | Optional Discord channel ID for voice-message transcription (`0` disables STT) |
| `YANIKO_STT_CHANNEL_MENTIONS` | Optional JSON map `{"<channel_id>": {"<author_id>": <mention_id>}}` for STT mention routing |

Keep upstream keys, tokens, and cookies in an external secret store. Materialize
protected files for systemd `LoadCredential` and expose each credential only to
its owning service. Endpoint variables belong to the host-side service
environment. The runtime container uses the Unix proxy instead of provider keys.

The conversation selector and `switch-model.py` accept `deepseek`,
`deepseek-fast` (`/model deepseek fast`), `astra`, `ember` and `helium`.
Register `opencode-go/deepseek-v4.1-flash-fast` and
`opencode-go/muse-ember-1.1` on LiteLLM's `/v1/responses` route
and grant it to the bot's virtual key before switching. Verify the key's model
list and a completed response with that exact ID. This paid model also handles
GPT recovery. Retain Luna for non-GPT recovery and Helium for image translation.
When the configured default is unchanged, workers read saved `muse` as `ember`
and `astra-fast` as `astra`. Other discontinued choices use the configured default.
Startup leaves the saved file intact.

The web broker sends one SearXNG request per query with `google cse`, `naver`,
`yahoo`, and `duckduckgo` selected. SearXNG queries eligible engines in parallel
and merges the results. The broker requests a four-second SearXNG deadline and
reports individual engine errors alongside any usable results.

The host-side broker uses the existing LiteLLM credential to call
`/v1/search/deepseek-search`. Grant that search tool to the bot's virtual key.
The native provider asks for supplemental results when SearXNG fails, returns
no usable links, or misses a domain explicitly requested with `site:`. The
proxy permits one request per registered turn. A call uses at most two seconds
of the remaining search budget, requests at most five results, and sends only
the search terms (up to 128 characters). Firecrawl handles page extraction.
Supplement diagnostics record the trigger, status, result count and duration.

To enable `/model banana`, register `google/gemini-nano-banana-3` on LiteLLM with
the upstream model `gemini/gemini-nano-banana-3` and the gateway's Gemini
credential. The bot's LiteLLM key needs access to that model on
`/v1/images/generations` and `/v1/images/edits`. Verify both routes with synthetic
images before enabling the profile. [LiteLLM model reference](https://models.litellm.ai/models/gemini-nano-banana-3).

Private deployment topology, provisioning, access, artifact transfer, acceptance,
and rollback live in the **external operator runbook**. Drain before stopping the
gateway, verify all workers are idle with no resident cleanup or lock pending,
and resolve any pending profile switch before restarting. See the
[voice overlay](../config/yaniko/voice/README.md) for optional XiaoZhi integration.

The installed namespace is `yaniko-bot`, including the systemd units, Compose
project, service account and groups, sockets, and managed directories. Before
cutover on an existing host, resolve pending profile switches using the
installation that created them. Follow the external operator runbook to move
host-owned state and credential bindings together with the runtime and retain a
rollback point.

## Local verification

Run these checks from the repository root and review any generated guide changes.

```sh
python3 scripts/bot-guide.py build
python3 scripts/verify_docs.py
git diff --check
```

For an exported tree, run `python3 scripts/verify_docs.py --public-tree` inside the export.

For runtime unit tests, use an isolated Python environment with `aiohttp` and
`discord.py`. Stock chart tests use Pillow and GNU Unifont (`unifont.otf`),
which must be discoverable by Pillow on the test host.
Unix peer-credential checks require Linux `SO_PEERCRED`. Select named tests and synthetic checks for the affected boundary.

```sh
PYTHONPATH=tests python3 -m unittest -v test_yaniko_topic_router.TopicRouterTests.test_relay_admission_through_send
python3 tests/e2e_web_broker.py --source .
python3 tests/e2e_conversation_policy.py
```

The synthetic web broker check uses Unix request framing and stubbed upstream
replies. It exercises search, extraction, and rejection boundaries locally.

### Responses completion diagnostics

The model proxy records one `model_responses_attempt` event per text Responses
attempt. It includes the requested and attempted model routes, forwarded output
cap and effort, upstream HTTP status, terminal event and status, recognized
incomplete reason, reported cap and usage when supplied, and the proxy's
disposition. Calls within a registered turn share a hash-derived `turn_tag`.
The event contains operational metadata only. Match its `turn_tag` to
`resident_turn` and the relay’s `turn_tags` list. Each worker attempt has
its own tag. The relay records the requested policy and follow-up relation.
The worker reports the effective policy, evidence and duplicate counts, and
whether synthesis recovered an answer. The existing single-channel history
retains tags and delivery status alongside recorded turns for the same 48 hours.

Ember quick turns allow 105 seconds for the initial run, leaving 40 seconds
inside the runner deadline for interruption and recovery. Text-only Ember
calls keep the profile's low effort because disabled reasoning serializes to
an unsupported `none`. If tool replay times out or returns HTTP 400 after
evidence was collected, the runner can synthesize once without repeating
the searches. Failed synthesis also emits evidence counts for diagnosis.

When the runner exhausts its Responses continuations after research, it can
make one fresh synthesis call with the captured evidence and the remaining turn
budget. A turn that still has no usable answer follows the `partial_response`
failure path.

The [synthetic probe](../tests/e2e_responses_terminal.py) compares native
tool-result replay with a fresh synthesis of the same evidence through the
operator Unix socket. Run it on the proxy host with socket access. Use
`--profile sol` for a second model or `--output-cap 64` for a deliberately
short final-synthesis budget. Inspect the returned model before interpreting a
result. The probe prints metadata and checks for the two fixture findings.

```sh
python3 tests/e2e_responses_terminal.py --profile ember
```
