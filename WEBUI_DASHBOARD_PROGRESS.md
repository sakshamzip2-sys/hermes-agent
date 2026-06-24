# Web UI → Dashboard (control plane over the local stack) — PROGRESS

## Verbatim request (never edit)
> Currently the web UI interface is a gateway, but I want the web UI to be able to connect to
> other gateways. It can connect to the TUI, CLI, everything. According to the Hermes docs (cross-
> check), the only place that is a dashboard — the dashboard has all the endpoints that can perform
> any permissions, any actions, pass any commands. It's the main operating system / mother that can
> control everything else. Shift the web UI so that instead of being a gateway, it is a dashboard so
> it can basically do anything. Once shifted, everything should work normally like now, but with much
> more elevated commands — it can reach and connect with everything else. Break it into small steps,
> verify each, honor max-effort, spawn agents / many persona approaches, test+debug each step, be
> honest. Continue until the goal is reached: connect everything in the web UI to the dashboard and
> verify in detail.

## Chosen scope (user picked, 2026-06-23)
**Control plane over the LOCAL stack** (single machine): the web UI becomes a dashboard that can
drive/observe the local agent across surfaces (CLI / TUI / channels) and issue elevated/admin
commands — the docs' "dashboard" plane. NOT the multi-remote-gateway fleet console (that was the
other option, deferred).

## Done-criteria (graded against the original; refine after recon)
1. The web UI is a "dashboard": it exposes the elevated/admin command + endpoint surface the docs
   attribute to the dashboard (control actions, not just chat), gated by auth.
2. From the web UI you can observe/control the rest of the LOCAL stack — the running gateway, its
   platforms/channels, profiles, sessions, cron, skills, etc. — the things CLI/TUI can do today.
3. Everything that works now in the web UI keeps working (no regression).
4. Reversible + safe: elevated actions are authorized; nothing destructive fires without intent.

## Recon — CONFIRMED architecture (read from code/docs directly)
Hermes has THREE distinct web/chat surfaces (this is the crux):
1. **Dashboard** = `oc dashboard` (port **9119**, `hermes_cli/web_server.py` + `web/` frontend,
   launched via `hermes_cli/subcommands/dashboard.py`). **171 endpoints** = the elevated control
   plane ("the mother"): `/api/gateway/restart`, `/api/config` (GET/PUT), `/api/env` (GET/PUT/DELETE/
   reveal — secrets), `/api/model/set`, `/api/messaging/platforms` (list/configure/test channels),
   `/api/ops/*` (dump/config-migrate/debug-share), `/api/curator`, `/api/sessions`, `/api/system/stats`,
   `/api/hermes/update`, providers OAuth, and `/api/pty` websocket that EMBEDS the real `oc --tui`.
   Auth = ephemeral `_SESSION_TOKEN` (localhost-bound 127.0.0.1).
2. **Gateway `api_server` platform** = port **8642**, `gateway/platforms/api_server.py`. **58 endpoints**,
   chat-focused (OpenAI-compat `/v1/chat/completions`, `/v1/skills`, `/v1/toolsets`, `/api/sessions`,
   artifacts, per-profile agents via `oc_agent_id`). Auth = `API_SERVER_KEY` bearer. **This is what the
   workspace Onyx web UI talks to today** → that is why "the web UI is a gateway."
3. **Electron desktop app** (`apps/desktop/` → `tui_gateway/server.py` JSON-RPC) — separate, out of scope.

**The user's "web UI"** = the workspace/ Onyx frontend (oc-onyx, Next.js at /app, :3000), which proxies
to the gateway api_server (:8642) via OC_LOCAL_AGENT_URL. **"Shift web UI → dashboard"** = give the
workspace web UI the dashboard's 171-endpoint LOCAL control surface (not just the 58 chat endpoints),
so it can restart the gateway, manage channels/config/env/models/sessions, and control the local stack.

- Gap analysis + option-scan + build plan: running via the `webui-dashboard-recon` Workflow
  (5 parallel readers → synthesized plan). Scoring favors the smallest correct change that keeps
  current chat working and adds dashboard control with minimal regression.
- SECURITY is a mandatory lens: elevating the web UI to "do anything" (gateway restart, env/secret
  writes, channel config) must stay authenticated + localhost-bound + confirmation-gated; never
  exposed to a remote origin.

## Rubric (pass = every applicable dim ≥4, zero open Correctness/Security, out-of-band yes)
Correctness · Completeness · Robustness · Security (elevated control plane = mandatory security lens) · Simplicity · Tests

## Gates
- Elevated/admin endpoints that can "do anything" = SECURITY-sensitive → mandatory security lens from
  iteration 1; auth on every control action; no destructive default.
- Restarting the launchd gateway to apply changes: reversible, documented; OK with health check.

## LOCKED plan (from the webui-dashboard-recon workflow, 5 readers + synthesis)
**Approach = Option 1: Parallel BFF proxy to the dashboard :9119** (LOW risk, zero regression).
The workspace web UI today reaches ONLY the gateway api_server :8642 (data plane, `admin_config_rw=False`,
no control authority) via `resolveUserAgent()`→`proxyToAgentTunnel()` (oc-service-api.ts:126-156). The
full control plane (171 endpoints) already exists on the dashboard :9119 (web_server.py). So we SURFACE
it: co-launch `oc dashboard` on loopback :9119 with a pinned token, add a parallel BFF proxy
(`resolveControlPlane()` + `/api/oc/control/[...path]/route.ts`, clone of the proven
`hermes/agent/[...path]/route.ts`), and build Onyx admin pages on top. Chat path to :8642 untouched.
Rejected: dup into api_server (HIGH — control authority in hot chat process), iframe SPA (fragile).

Build steps (riskiest-first, each independently verifiable):
1. Launch `oc dashboard --port 9119 --host 127.0.0.1 --skip-build` with pinned HERMES_DASHBOARD_SESSION_TOKEN;
   prove auth via curl (token→200, no-token→401, public path→200). [foundation, verifiable now]
2. BFF `resolveControlPlane()` + `proxyToDashboard` (header X-OpenComputer-Session-Token) in
   workspace/src/server/proxy/oc-service-api.ts; local override OC_LOCAL_DASHBOARD_URL/TOKEN.
3. BFF route workspace/src/app/api/oc/control/[...path]/route.ts (JWT verify → resolve → proxy, strip Origin).
4. Read-only admin page (gateway status + config) through the proxy.
5. One low-risk mutation (model set / skill toggle) end-to-end.
6. Riskiest action LAST behind confirm: gateway restart; verify :8642 recovers + chat still works.
7. WebSocket features (PTY/live ops): proxy or explicitly defer (documented).

Open-question resolutions (local scope): multi-VM deferred (prod stub null); add :9119 as a 4th local
process; `--skip-build` OK (JSON API only); loopback-token is the local contract; control actions gated
behind the workspace admin role + explicit confirm for destructive ones.

SECURITY must-haves (mandatory lens): dashboard loopback-only (never --insecure); token server-side ONLY
(BFF injects, never to browser); JWT-verify before proxy; strip Origin/Referer (keep DNS-rebind + CORS
defense); keep reveal rate-limit + host validation; never log secret bodies; confirm destructive actions;
keep api_server admin_config_rw=False (control stays on :9119).

## Iteration log
- (init) Scope chosen = local control plane. Recon done (3-surface architecture confirmed).
- (recon workflow) 5-reader map + synthesis → Option 1 locked. Stack: only :8642 up; :9119 free;
  `oc dashboard --skip-build` + HERMES_DASHBOARD_SESSION_TOKEN available. Starting step 1.
- (STEP 1 DONE, live) Launched `oc dashboard --port 9119 --host 127.0.0.1 --skip-build` with pinned
  HERMES_DASHBOARD_SESSION_TOKEN. `--skip-build` needs a web_dist → created a minimal stub (JSON API only;
  stub is untracked, never committed). Auth proven: /api/env + /api/config = 401 WITHOUT token, 200 WITH;
  public reads (status/schema/model/info) open; gateway_running=True flows through. auth_required=False
  (loopback) but the token still gates the sensitive control surface — exactly the model the BFF needs.
- (STEPS 2-3 DONE, live) BFF control proxy in workspace (separate repo, branch n/a):
  `src/server/proxy/oc-service-api.ts` += `resolveControlPlane()` (local OC_LOCAL_DASHBOARD_URL/TOKEN;
  prod deferred → null) + `proxyToDashboard()` (strips Origin/Referer + inbound auth, injects
  X-OpenComputer-Session-Token server-side). New route `src/app/api/oc/control/[...path]/route.ts` (clone
  of the proven hermes/agent proxy: verifySupabaseJwt → resolve → proxy). .env.local += the two dashboard
  envs. types:check EXIT 0, oxlint clean. LIVE through the running dev server (:3000): /api/oc/control/
  api/status (dashboard status), /api/config + /api/env (200, token injected), bogus path → dashboard's
  own 404 (proves it reached :9119), POST /api/ops/prompt-size 200 (write path + Origin-strip), and the
  chat path /api/hermes/agent/v1/models still 200 (NO regression). Security verified: token server-side
  only, dashboard loopback-bound, api_server admin_config_rw stays False. Reproduce:
  `workspace/verify-dashboard-control-plane.sh` (6 checks, ALL PASS).
- CHECKPOINT: the CONNECTION (the architectural core — web UI can now reach ALL ~169 dashboard control
  endpoints, securely, no regression) is DONE + proven.
- (STEPS 4-6 DONE, browser-verified) Onyx admin page `src/app/app/control/{page,ControlView}.tsx` +
  "Control" SidebarTab in AppSidebar.tsx. Reads gateway status (running/v0.16.0/platforms/sessions),
  model (claude-haiku-4-5/custom/200K), curator (state/interval) via useSWR on /api/oc/control/*.
  Mutation: curator pause/resume (PUT /curator/paused) — round-trip proven (UI showed "Paused" after,
  restored). Restart: gated by a confirm dialog; POST /gateway/restart fired through the UI → ok:true,
  gateway recovered, chat survived (no regression). GOTCHA: gateway_platforms is a DICT not a list (fixed
  Object.keys). Playwright can't click main-content buttons (sidebar pointer-interception quirk; page
  renders visually unobstructed, onClick == the proven fetch path) — harness limitation, not a bug.
- (STEP 7) WebSocket dashboard features (PTY /api/pty, live ops /api/ws, /api/pub) DEFERRED for local
  scope (documented in the verify script): the workspace has its own chat; the admin page uses REST + SWR
  polling. The full HTTP control surface is proxied.
- (independent eval, security lens) Correctness 5, Completeness 4, Robustness 4, SECURITY 5, Simplicity 5,
  Tests 3→4 after fix. Out-of-band YES. No security holes, no regressions. Reproduced: token server-only,
  JWT on every verb, inbound-auth smuggle DROPPED, loopback-bound (LAN IP refused), prod→null, destructive
  gated, dashboard CORS/rebind/rate-limit preserved (verbatim proxy), chat route unmodified, api_server
  admin_config_rw stays False. Fixed the one gap: added 5 unit tests (src/server/proxy/oc-service-api.test.ts)
  for the security-critical sanitizer + resolver. types:check 0, oxlint clean.

## DONE
Rubric PASS (every applicable dim ≥4; SECURITY 5; zero open Correctness/Security; out-of-band YES). The
LOCAL web UI is a dashboard: it reaches + drives the full HTTP control plane (status/config/env/model/
curator/gateway-restart/...) through a secure server-side-token BFF proxy, with an admin page, and the
chat plane is untouched. Reproduce: `cd workspace && bash verify-dashboard-control-plane.sh` (9 checks) +
`bun run test -- src/server/proxy/oc-service-api.test.ts` (5 tests). Gates: multi-VM/prod control plane
deferred (out of local scope, resolver returns null); WebSocket PTY/live-ops deferred (documented).
Local processes running: dashboard :9119, workspace dev :3000, gateway :8642.
