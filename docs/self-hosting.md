# Self-hosting

## Runtime setup

1. Provision the Linux ARM64 boundary for the pinned [Hermes Compose service](../config/yaniko/compose.yaml), rootless Docker, and [systemd units](../config/systemd/). The reviewed runtime installers pin Python and dependency versions. Use a separate environment for source tests.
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
environment. The Hermes container uses the Unix proxy instead of provider keys.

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

Run from the repository root:

```sh
python3 scripts/verify_docs.py
python3 scripts/verify_docs.py --public-tree
python3 scripts/bot-guide.py build
PYTHONPATH=tests python3 -m unittest -v test_yaniko_verify_docs
git diff --check
```

For runtime unit tests, use an isolated Python environment with `aiohttp` and
`discord.py`. Stock chart tests use Pillow and GNU Unifont (`unifont.otf`),
which must be discoverable by Pillow on the test host.
Unix peer-credential checks require Linux `SO_PEERCRED`. Use named tests for
ordinary edits, and use the full pattern `test_yaniko*.py` when verifying a
cross-cutting change.

```sh
PYTHONPATH=tests python3 -m unittest -v test_yaniko_topic_router.TopicRouterTests.test_relay_admission_through_send
python3 tests/e2e_web_broker.py --source .
```

The synthetic web broker check uses Unix request framing and stubbed upstream
replies. It exercises search, extraction, and rejection boundaries locally.
