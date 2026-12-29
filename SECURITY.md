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

podtrans is a **local, single-user tool**. The HTTP servers (`podtrans serve`
and `podtrans coordinator`) bind to `127.0.0.1` by default and have **no
authentication** — treat the machine as the trust boundary. Do not bind them
to a public interface (`--host 0.0.0.0`) unless you place your own auth proxy
in front of them. Cluster worker RPCs (`/internal/*`) accept an optional
`--cluster-token`; set it whenever the coordinator is reachable beyond
localhost. Artifact promotion is fenced by lease tokens so a stale worker
cannot overwrite newer outputs.

Hardened surfaces (audit pass, 2026-12):

- Uploads are capped (`MAX_UPLOAD_BYTES`, 500 MiB) and rejected before the
  whole body is buffered; rejected uploads leave no job directory behind.
- `window_sec` / `window_overlap_sec` are validated (> 0, overlap < window).
- Glossary terms and translations are length-capped.
- Artifact downloads resolve the path and require it to stay inside the job
  directory (blocks `../` escape via a tampered state file).
- Per-job configs are deep-copied — concurrent jobs cannot race on shared
  window settings.
- All subprocess calls use argument lists (no shell), inspect return codes,
  and raise structured `AudioError` / `BackendError` instead of silent
  fallbacks.
- Credentials are read from config file or environment variables
  (`DEEPSEEK_API_KEY`); the repository never contains keys
  (scanned: no secret patterns committed).

## Dependencies

Audited with `pip-audit` (OSV): zero known vulnerabilities in the declared
dependency set at the time of the last audit. CI runs tests on every push;
`pip-audit` can be run locally with:

```bash
pip install pip-audit
pip-audit
```

## Integrity & signatures

Releases are signed with SSH signatures (Ed25519):

- Git tags are SSH-signed (`git tag -s`); `tools/verify-release.sh <tag>`
  verifies the tag and every `dist/` artifact signature.
- Signing principal: `272769682+prob-Avahh-real@users.noreply.github.com`
  (allowed signers: `docs/allowed_signers`).
