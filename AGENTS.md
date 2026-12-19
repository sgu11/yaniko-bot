# Yaniko Bot

Use Korean by default. Keep identifiers, exact formats, and source paths intact.

| Rule | Enforcement |
| --- | --- |
| Keep canonical docs and links valid. Keep private environment details out of source | `python3 scripts/verify_docs.py`, plus `--public-tree` for an export |
| Keep `AGENTS.md` canonical and `CLAUDE.md` a relative symlink | `python3 scripts/verify_docs.py` |
| Keep the public guide generated from Markdown | `python3 scripts/bot-guide.py build`, then check the generated diff |
| Prove runtime changes at the affected boundary | Named unittest methods and the applicable synthetic E2E under [tests](tests/) |
| Syntax-check edited shell scripts and review the final patch | `bash -n <script>`, `git diff --check`, `git status --short` |
| Keep runtime tools, mounts, and installed artifacts aligned | [Deployment manifest](config/yaniko/deployment-files.json), [isolation verifier](scripts/yaniko/verify-isolation.py), and the external operator runbook |

- Reviews, explanations, diagnoses, and status checks are read-only. Scope
  implementation to the request, preserve unrelated work, and honor source-only,
  no-commit, no-push, and no-deploy instructions. Follow the authorized operator
  workflow for publication and deployment.
- Use the external operator runbook for private topology, access, deployment,
  and rollback. Verify the target, mounts, artifact identity, backup, and idle
  state before host changes. Keep secrets, credentials, history, and mutable
  state host-owned. Synthetic Discord acceptance stubs the send boundary.
- Drain before stopping the gateway. On every configured worker, confirm idle,
  resident cleanup, and a free turn lock. A drain timeout blocks a stop.
- Keep the pinned base image, read-only `yaniko_runtime` mount, and tracked empty env mount.
  Validate external Whale-chan inputs against the [source pins](config/yaniko/whalechan/SOURCE.md).
- Run a profile switch with `--check` before publication. Resolve a pending
  switch using the external operator runbook before starting Discord or applying
  another profile.
- Select up to five fully qualified unittest methods for ordinary changes.
  Expand when explicitly requested or when a concrete security, data-loss, or
  migration risk requires it. Use Linux for peer credentials and the documented
  Pillow/font setup for rendering. Inspect rendered output for visual changes.
- Keep the closest [canonical docs](README.md#문서) current when a
  contract changes. Put durable checks in code and tests.
