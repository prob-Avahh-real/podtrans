# Security Policy

## Reporting a vulnerability

Report privately via GitHub: **Security → Report a vulnerability**
(https://github.com/prob-Avahh-real/podtrans/security/advisories/new), or
email the maintainer. Do not open a public issue for a suspected
vulnerability. We aim to acknowledge within 5 days and patch within 30.

## Supported versions

| Version | Supported |
|---|---|
| latest release (>= 0.1.0) | ✅ |

## Security model

podtrans is a **local, single-user tool**. The HTTP server (`podtrans serve`)
binds to `127.0.0.1` by default and has **no authentication** — treat the
machine as the trust boundary. Do not bind it to a public interface
(`--host 0.0.0.0`) unless you place your own auth proxy in front of it.

Hardened surfaces (audit pass, 2026-12):

- Uploads are capped (`MAX_UPLOAD_BYTES`, 500 MiB) and rejected before the
  whole body is buffered; empty uploads are rejected; rejected uploads leave
  no job directory behind.
- Active jobs are capped (`MAX_ACTIVE_JOBS`); excess submissions return 429.
- `window_sec` must be > 0; `window_overlap_sec` must be >= 0 and < window.
- Glossary terms and translations are length-capped; glossary language keys
  must be in the supported language allowlist. Glossary writes are atomic.
- Artifact downloads resolve the path and require it to stay inside the job
  directory (blocks `../` escape via a tampered state file).
- RSS watch accepts only `http`/`https` feed, enclosure, and cover URLs.
  Downloads are size-capped. Job ids, languages, artifact kinds (including
  `youtube_pack`), and feed languages stay allowlisted; traversal returns 404.
- Live RSS feeds include only `publish_state=published` episodes. Draft edits
  after publish return 409.
- Per-job configs are deep-copied — concurrent jobs cannot race on shared
  window settings.
- Interrupted jobs recover on startup when the upload is still on disk;
  otherwise they fail with an observable restart reason.
- Agent `inspect_audio` / `transcribe` only accept the session audio path.
- Cache keys must be SHA-256 hex; other keys are treated as misses.
- All subprocess calls use argument lists (no shell), inspect return codes,
  and raise structured `AudioError` / `BackendError` instead of silent
  fallbacks.
- Credentials are read from config file or environment variables
  (`DEEPSEEK_API_KEY`); the repository never contains keys
  (scanned: no secret patterns committed).

## Dependencies

CI runs `pip-audit` against the installed environment on every push.
Re-run locally with:

```bash
pip install pip-audit
pip-audit --skip-editable
```

## Integrity & signatures

Releases are signed with SSH signatures (Ed25519):

- Git tags are SSH-signed (`git tag -s`); `tools/verify-release.sh <tag>`
  verifies the tag and every `dist/` artifact signature.
- Signing principal: `272769682+prob-Avahh-real@users.noreply.github.com`
  (allowed signers: `docs/allowed_signers`).
