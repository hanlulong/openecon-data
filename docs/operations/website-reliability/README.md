# Website and MCP reliability

This server uses Nginx for public IPv4/IPv6 HTTP and TLS. Legacy MCP SSE routes go directly to the single MCP process on `127.0.0.1:3002`. Other website routes retain their existing Apache behavior behind loopback HTTP `8081` and HTTPS `8444`.

```mermaid
flowchart LR
    Client --> Nginx
    Nginx -->|MCP GET and message POST| MCP[Single MCP process :3002]
    Nginx -->|Other sites| Apache[Private Apache :8081 / :8444]
```

The original outage exhausted Apache's 150 workers with persistent MCP streams. This routing removes those streams from that worker pool. It preserves existing API authentication, WSGI, static-site rules and WebSocket handling on Apache.

See [backend memory management](backend-memory.md) for model sharing, build-cache loading, result-cache limits, and measurement caveats.

## Application protections

- `backend/mcp_stream_limit.py` admits at most 40 streams globally and 20 per client by default, immediately returning an overload response at capacity. Message POSTs remain outside the stream allowance. Settings validate positive limits and per-client <= global.
- `backend/mcp_transport.py` preserves legacy GET `/mcp` and POST `/mcp/messages/`, the endpoint event, UUID session query, 15-second heartbeats, tool generation, initialization, metadata and message format. Session closure removes its writer and closes all memory streams, including cancellation and send failure. Accepted HTTP messages enqueue within five seconds before returning 202; expired sessions return 404 and invalid JSON/UTF-8 returns 400.
- POST `/mcp` speaks Streamable HTTP (2025-03-26+) in stateless JSON mode: every POST is one self-contained exchange through the SDK session manager, which `main.lifespan` starts per application lifespan (503 + Retry-After until it runs). Successful answers to requests that do not echo one of our ids carry `mcp-session-id: stateless-<hex>`; it is never stored or validated. A GET echoing it is that client's optional notification stream and gets 405 before stream admission and outside the legacy stream-open rate bucket. Every other GET stays legacy SSE. DELETE gets 405. Unsupported `mcp-protocol-version` values on follow-up requests are ignored, as legacy always did. `MCP_STREAMABLE_HTTP_ENABLED=false` (both units read `.env`) restores POST `/mcp` 405 and the clients' legacy fallback.
- Before request logging buffers MCP POSTs, the body guard enforces a 1 MiB byte ceiling, a 10-second total receive deadline and 32 concurrent POST requests. Slots remain held until the inner ASGI request completes. CORS wraps overload/error responses.
- Existing query deadlines and request-rate policies remain in place. Tools and provider selection were not changed.

These are conservative operating limits, not a capacity benchmark. Application counters are per process; Nginx stream limits use shared zones. The POST allowance does not bound tool tasks and request metadata retained after HTTP 202. Sessions must successfully initialize within 30 seconds. After initialization, sessions with no pending RPC expire after 300 seconds without a valid JSON-RPC message delivered to the protocol server or a completed response. These defaults are configurable with `MCP_INITIALIZE_TIMEOUT_SECONDS` and `MCP_IDLE_TIMEOUT_SECONDS`. Server heartbeat comments do not renew the lease. Pending tool calls retain their session until a matching response/error is sent, then receive a fresh idle interval. Expiry normally ends SSE cleanly; blocked response sends have a bounded five-second cleanup grace. Continuously active clients or permanently pending calls can still occupy the finite stream allowance; strong fairness/account quotas require a separate policy. Future authentication configuration must explicitly wire transport dependencies and any OAuth setup.

Idle MCP clients must close and recreate their SSE and client-session contexts after expiry. The installed Python client does not automatically reopen a closed stream. The tested JavaScript SDK (1.29.0 with EventSource 3.0.7) automatically reconnects its stream but does not repeat MCP initialization; each replacement session can therefore expire unused. Reinitialize and rediscover tools on a fresh client/transport; an old message URL returns 404. Treat overload 503/Retry-After as admission failure and retry with a new session after the stated delay. Do not automatically replay a tool request whose outcome is unknown.

On initialization timeout only, the server sends a named `mcp-retry` SSE control event with `retry: 300000` before clean EOF. The [standard retry field](https://html.spec.whatwg.org/multipage/server-sent-events.html#event-stream-interpretation) asks cooperating clients to wait five minutes before reopening the unused stream. `MCP_INITIALIZE_RETRY_MILLISECONDS` accepts integers from 1000 to 3600000; its default is 300000. No JSON-RPC payload is sent. The installed Python client ignores the unknown event with a warning. A blocked or failed hint send still has the existing bounded cleanup grace.

No retry hint is emitted on fresh connection, initialized idle expiry, or ordinary disconnect. EventSource retains a received retry interval across later reconnects of that same object; a genuinely fresh client can connect immediately subject to existing admission limits. This mitigates connection churn without repairing missing client initialization. Clients can ignore the hint or synchronize their retries, and network failures can prevent delivery. Caps, leases and honest capacity-failure monitoring remain necessary. Restoring the old server code cannot clear retry intervals already held by remote clients.

This host allows 64 concurrent legacy streams across clients and 20 per client. Install `mcp-capacity.conf` as `/etc/systemd/system/openecon-mcp.service.d/capacity.conf` and keep its global allowance in sync with both MCP locations in `nginx.conf`. After a systemd reload and MCP restart, verify the startup log reports both limits and check a fresh public session after the Nginx reload.

The host-specific `mcp-initialization-retry.conf` snapshot sets the failed-initialization retry to `900000` milliseconds (15 minutes). Its deployment destination is `/etc/systemd/system/openecon-mcp.service.d/initialization-retry.conf`; it does not change application defaults. Apply it only with the reviewed MCP restart and public-session checks. The longer hint reduces reconnect churn only for clients that honor it; it does not repair missing client initialization or guarantee admission. Removing the override and restarting MCP restores the default for subsequent hints, while remote EventSource objects may retain a previously received interval until recreated.

## Search index integrity

The retrieval loader validates all codes/names/providers as equal-length lists of nonblank strings before opening the matrix. It requires a float32 matrix with one row per identity and 1536 columns. Invalid existing mmap artifacts fail without loading a second large NPZ; the legacy NPZ fallback remains available when mmap is absent. Loaded state is published only after validation and provider masks are ready.

The September 13 repair restores 514 missing live names and 521 missing names in the active name-vector build base using each artifact's exact existing provider/code order and unique database matches. Existing prefix names, identity arrays and all vectors stay unchanged. Dated historical backups remain unchanged. The append writer now appends all three metadata arrays, validates inputs before paid calls, and checks response count/index coverage and vector shape before writing. The weighted builder applies the same input/output guards. Individual artifact writes do not constitute a multi-file transaction; preserve backups and stage/review a full generation before future adoption.

## Server configuration snapshots

The adjacent files are the reviewed configuration for this existing host, not a generic unattended installer:

- `nginx.conf`: actual public routing/TLS configuration; MCP bypasses Apache and incoming forwarding headers are overwritten. Existing upload behavior is retained on other routes. Public HTTP serves ACME challenges from `/var/www/letsencrypt`.
- `apache-ports.conf` and `apache-frontend.conf`: private listeners and trusted forwarding. Existing Apache virtual hosts must also use the private ports, retain explicit public canonical addresses, and deny the former MCP fallback. Private virtual-host files are intentionally kept in protected server backups because some contain credentials.
- `nginx-restart.conf`: install as `/etc/systemd/system/nginx.service.d/website-reliability.conf`; restart the master on failure after five seconds. Run `systemctl daemon-reload` after installing the drop-in.
- `50-reload-website-servers`: the Certbot deploy hook validates both servers before reloading either. It uses this host's `/bin/systemctl` path.

Nginx allows 300 seconds for retiring worker generations. Persistent clients must reconnect when a generation is retired. Installing this setting does not retroactively change workers started without it. The migration used a targeted MCP restart to close their upstreams and let them drain normally. **Do not kill individual Nginx workers:** isolated testing showed that forced worker exit can leave stale shared connection-limit counters. Normal upstream closure and configured shutdown timeouts preserve/reuse those counters.

HTTP/2 is deliberately deferred: Apache's existing Upgrade advertisement caused protocol errors in rehearsal. HTTP/1.1 and WebSocket forwarding remain supported.

All eight existing certificate renewal configurations use webroot without an Apache installer. They passed Certbot staging reconfiguration tests without changing live certificate hashes. Keep the root-owned hook executable and `snap.certbot.renew.timer` enabled. If changing ingress ownership again, migrate renewal settings with it; do not restore public Apache routing while leaving mismatched renewal ownership.

## Local availability monitoring

The Python scripts are in `scripts/website_reliability`. The monitor runs as the existing nonroot `hanlulong` user, using the installed backend Python environment. Install root-owned snapshots of all three runtime scripts under `/usr/local/lib/openecon-website-monitor`, plus the adjacent service and timer under `/etc/systemd/system`. Then run `systemctl daemon-reload` and enable/start `openecon-website-monitor.timer`.

The timer starts a check five minutes after the preceding run finishes. It does not overlap runs or create GitHub workflows. The service restricts writes to its state directory and kills the entire probe control group if its 300-second deadline is exceeded.

Each run checks:

1. All 20 configured hostnames over HTTP/HTTPS and IPv4/IPv6: 80 bounded probes with four curl jobs at a time. Curl ignores user configuration and proxies, verifies TLS, permits only HTTPS redirects, and requires the expected canonical hostname.
2. One public MCP session: initialization, tool discovery (`query_data`) and closure. Scheduled checks invoke no data tool or paid query.
3. Both local backend health endpoints, requiring HTTP 200 and JSON `status: "ok"`.

Results are atomically written to `/var/lib/openecon-website-monitor/latest.json`, with timestamps and explicit `HEALTHY`, `DEGRADED`, `DEGRADED_OTHER` or `FAILED` final status. `RUNNING` indicates an incomplete check. Status is computed per site group: the OpenEcon group (every host whose canonical target is `openecon.ai` or a subdomain — `data.openecon.ai`, `openecon.ai`, `www.openecon.ai`, `deepecon.ai`, `www.deepecon.ai` — plus the MCP session probe and both backends) decides `FAILED` and the nonzero exit. Failures on the other vhosts are listed in `other_failed_checks` with status `DEGRADED_OTHER` and exit zero, so an unrelated vhost cannot hide an OpenEcon state change. Only the known `app.hansearch.com` and `agent.hansearch.com` HTTP 503 outcomes count as known degradation (`DEGRADED`); TLS/transport failures or changed failure statuses on those hosts are reported as other-group failures. Recovery to 200 is healthy. OpenEcon-group failures exit nonzero and appear in the local journal. No push notifier is wired yet (it needs a user-supplied webhook).

```bash
systemctl status openecon-website-monitor.timer
journalctl -u openecon-website-monitor.service --since today
/home/hanlulong/OpenEcon/backend/.venv/bin/python /usr/local/lib/openecon-website-monitor/monitor.py --status --output /var/lib/openecon-website-monitor/latest.json
```

The status command returns a fresh, complete FAILED report with its actual failed checks and a nonzero exit. MCP failures include allowlisted stage/method/error codes, HTTP status and numeric Retry-After where available; raw exception messages, bodies and session URLs are excluded. Missing, stale, in-progress and invalid reports remain distinct failures. The status command rejects incomplete, contradictory or older-than-ten-minute results. Monitoring originates on this server and provides local detection, not external outage notifications. It does not certify authenticated user workflows, every WebSocket client or economic-query correctness.

Website failures also retain `failed_probe_details` in the journal summary, so a later successful run cannot erase the transport evidence. Only failed configured host/scheme/IP-family combinations are included, with validated HTTP and curl exit codes, TLS/canonical-target booleans and finite elapsed time from zero to 60 seconds. Raw curl stderr, URLs, response bodies and extra fields are excluded. `failure_details.websites.failed_probe_details` covers the fatal OpenEcon-group rows; other-group failures carry the same allowlisted evidence in `other_failure_details.websites` (emitted for `DEGRADED_OTHER` and `FAILED` alike), so an unrelated vhost outage keeps its journal evidence without deciding the exit code. This adds diagnostics without changing failure status, known degradation or exit codes.

## Verification and remaining work

The repair passed 78 transport/admission/rate/wiring tests, including the installed SDK's tool execution, request metadata forwarding, cancellation, session churn, malformed payloads, bounded enqueue and request-body behavior. Isolated Nginx tests covered shared limits across reloads, URI variants, counter reuse and automatic master recovery. Public checks verified TLS/aliases, authentication denial, legacy SDK behavior, malformed-message 400, expired-session 404, oversized-body 413, CORS and zero Apache MCP upstream connections. A real public World Bank query matched the official provider response.

Run the focused backend tests from `backend/` with the installed environment:

```bash
env -i PATH=/usr/local/bin:/usr/bin:/bin PYTHONPATH="$(dirname "$PWD")" NODE_ENV=test OPENROUTER_API_KEY=test-only-key JWT_SECRET=test-only-secret DISABLE_MCP=1 DISABLE_BACKGROUND_JOBS=1 ENABLE_METADATA_LOADING=false OPENECON_EMBED_FIXTURES=replay OPENECON_SELECTOR_FIXTURES=replay .venv/bin/python -m pytest --noconftest tests/test_mcp_transport.py tests/test_mcp_session_lease.py tests/test_mcp_reconnect_backoff.py tests/test_embedding_index_integrity.py tests/test_mcp_stream_limit.py tests/test_mcp_rate_limit_middleware.py tests/test_mcp_stream_wiring.py tests/test_mcp_session_metrics.py tests/test_mcp_streamable_http.py -q
```

`tests/test_mcp_streamable_http.py` covers the Streamable HTTP dispatcher with the Python SDK client and isolated apps; with `MCP_JS_SDK_ROOT` set it also round-trips the real TypeScript `StreamableHTTPClientTransport`.

MCP log shape (for journal greps): each POST `/mcp*` and each stateless-session GET writes one `"MCP request"` record after completion, with `mcp_method` and `status_code`, instead of a received/completed pair. initialize, tools/call, status >= 400 and unparseable or batch bodies log INFO with sanitized headers; tools/list logs compact INFO; ping, notifications and the stateless GET's 405 log DEBUG. GET `/mcp` session opens keep INFO `"Request received"` with user-agent, `"MCP client connected"` keeps the clientInfo, and per-session metrics are the single INFO `MCP session closed` line (opened/expired and stream admitted/released are DEBUG). The SDK's per-message INFO lines (`mcp.server.lowlevel`) are capped at WARNING. uvicorn access lines for `/mcp*` below 400 are dropped; >= 400 stays, which is the only record of body-guard 408/413/503 rejections.

`tests/test_mcp_js_reconnect.py` additionally runs the real JavaScript reconnect regression when Node and `MCP_JS_SDK_ROOT` (the path to an existing `@modelcontextprotocol/sdk` package) are provided. It installs nothing and otherwise reports a skip. Include it with that environment variable when changing SSE lifecycle behavior. It checks six-second retry timing, the five- and fifteen-minute directives, immediate fresh-client recovery and cancellation of scheduled retries on explicit close, using an empty local tool list. The long-delay checks wait past the old three-second retry; they do not wait five or fifteen minutes. Use separate full-interval tests for wall-clock timing and production observation over multiple retry periods to assess actual admission pressure.

Two separate application endpoints remain unavailable: port 8080's saved SSH origin refuses connections, while port 7788 has no identified project/startup service. Restore the intended origin/project before replacing these 503 responses. API streaming, Jupyter and n8n still share Apache workers; migrating them directly requires preserving their authentication and WebSocket behavior. CPU, memory and host availability remain shared.

Before deploying or rolling back future changes, preserve current configurations, review differences, validate both servers, test the actual public MCP session, and verify renewal ownership. The server's protected recovery directory contains exact original configurations and hashes; credentials, private backups and unrelated working-tree changes are not published here.
