# Sources of the vendor material in this folder

One entry per file. Files are kept exactly as received; verify them with the SHA-256 below (PowerShell: `Get-FileHash -Algorithm SHA256 <file>`).

**Two versions of the OpenAPI document are kept.**
* The vendor corrected the `/v1/account` schema after 2026-10-30.
* Both files are original responses, saved byte-for-byte. Neither has been edited.
* Their differences are recorded in [CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md).

| File | Version | Status |
|---|---|---|
| `openapi-v1.json` | Retrieved 2026-10-30 | **Superseded**; kept as evidence. The adapter and its tests (`backend/tests/test_agent_central.py`, which pins this hash) are still built against it |
| `openapi-v1-2026-10-31.json` | Retrieved 2026-10-31 | **Current public contract.** The adapter is not yet updated to it (see [../../AGENT_CENTRAL_ADAPTER.md](../../AGENT_CENTRAL_ADAPTER.md) §8.6) |

## openapi-v1.json (2026-10-30, superseded)

| | |
|---|---|
| Source URL | `https://mcp.agentcentral.to/v1/openapi.json` (no redirect; final URL identical) |
| Retrieved | 2026-10-30 14:24:51 UTC (server `Date: Fri, 30 Oct 2026 14:24:54 GMT`) |
| Retrieved by | Claude Code, on the explicit authorisation of the account owner's contractor (taj) for this single URL |
| Request | One unauthenticated `GET` over HTTPS, `Accept: application/json`; **no API key, cookie or other credential sent** |
| Response | HTTP 200, `Content-Type: application/json; charset=utf-8`, `Cache-Control: public, max-age=300`, `ETag: W/"45348-GSl+JkldbMLZpExRZ3z7VHkIn98"` |
| Size | 283,464 bytes (minified JSON, no line breaks, so Git line-ending conversion can't alter it) |
| SHA-256 | `4c64cc691786c1931c9addbc56458c24b54ef36a48e5a19568775959f67e6c27` |
| Validation | Valid UTF-8 JSON object; `openapi: "3.1.0"`; `info.title: "agentcentral read-only REST API"`, `info.version: "v1"`; 98 paths, all `GET`; security scheme `bearerAuth` (HTTP bearer); 195 component schemas |
| Modified | No: saved byte-for-byte from the response (hash checked before and after saving) |
| Reviewed | Full checklist pass 2026-10-30: [REVIEW-openapi-v1-2026-10-30.md](REVIEW-openapi-v1-2026-10-30.md) |

## openapi-v1-2026-10-31.json (2026-10-31, current)

| | |
|---|---|
| Source URL | `https://mcp.agentcentral.to/v1/openapi.json` (no redirect: `--max-redirs 0`; final URL identical) |
| Retrieved | 2026-10-31, request 00:36:47–00:36:52 UTC (server `Date: Sat, 31 Oct 2026 00:36:51 GMT`) |
| Retrieved by | Claude Code, on the explicit authorisation of the account owner's contractor (taj) for this single URL (S5d Phase 1) |
| Request | One unauthenticated `GET` over HTTPS only (`curl --proto =https`), `Accept: application/json`; **no API key, cookie or other credential sent**. Saved to a temporary file first, validated, then copied here |
| Response | HTTP 200, `Content-Type: application/json; charset=utf-8`, `Content-Length: 286110`, `Cache-Control: public, max-age=300`, `ETag: W/"45d9e-kViug81ccCKAaOgAtg+wftdHFrk"`, served through Cloudflare |
| Size | 286,110 bytes (minified JSON, no line breaks) |
| SHA-256 | `528639f3cd54374ff57be1513f09acea2775b733b1f43a6ba0bd49b9293e7df0` (identical for the temporary file and the saved copy) |
| Validation | Valid UTF-8 JSON object; `openapi: "3.1.0"`; same title, version and server; 98 paths, all `GET`; 195 component schemas; `bearerAuth`; every `$ref` resolves |
| Modified | No: byte-for-byte copy of the response |
| Reviewed | Diff against the 2026-10-30 version: [CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md](CHANGES-openapi-v1-2026-10-30-to-2026-10-31.md). The unchanged parts keep the 2026-10-30 review |

## Vendor written answers: not on file

* **The 2026-10-29 email:** `vendor-response-2026-10-29.md` is missing (searched 2026-10-30; see [README.md](README.md)).
* **The written response that confirmed the `/v1/account` correction (received before 2026-10-31):** not saved here either. Its content is known only from the account owner's summary in the S5d instruction.
* **What to do:** the owner saves both verbatim, with sender and date, and adds an entry here. Neither has been reconstructed.
