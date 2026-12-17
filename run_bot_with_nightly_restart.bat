@echo off
REM ===========================================================================
REM  run_bot_with_nightly_restart.bat  --  Fix #7, post-5/21 incident plan
REM ---------------------------------------------------------------------------
REM  Overnight crash-resilience wrapper for the Target bot.
REM
REM  The bot is run unattended overnight. If app.py exits or crashes at 3am,
REM  this loop relaunches it immediately so the bot is not dead until morning
REM  (and does not miss a drop).
REM
REM  There is intentionally NO timed runtime cutoff: the operator stops the
REM  bot manually each morning, so a MAX_RUNTIME cutoff would never fire.
REM  This wrapper exists purely to survive crashes while unattended.
REM
REM  Usage:  double-click, or run from a cmd window in the repo root.
REM  Stop:   press Ctrl+C once. app.py shuts down cleanly (exit code 0) and the
REM          wrapper then STOPS instead of relaunching (2026-09-15 fix). If the
REM          batch's own "Terminate batch job (Y/N)?" prompt also appears, answer Y.
REM          Restart by re-running this script (a fresh top-of-file run).
REM ===========================================================================

setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

REM Python venv path differs per machine: some boxes use .venv (dot-prefixed),
REM this desktop uses venv (no dot) and it has the full deps. Auto-detect
REM whichever actually exists on disk so the wrapper runs everywhere without a
REM per-machine edit. Pointing at the wrong/missing one was BOTH the 2026-05-22
REM failure (venv\ was a broken stub -> ModuleNotFoundError: zendriver) AND the
REM 2026-06-04 failure (.venv\ absent on this desktop -> guard hang on boot).
set "PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%~dp0venv\Scripts\python.exe"
set "LOGDIR=%~dp0logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
set "RUNLOG=%LOGDIR%\bot_restart_wrapper.log"

REM Target production stack (app.py also defaults this, set explicitly anyway).
set USE_RESILIENT_STACK=1
REM  2026-09-04: sweep rate stays 3.0/s (operator requirement). The 403 tarpit was
REM  caused by TWO app.py instances running at once (orphan under system Python +
REM  the venv bot = ~6/s) plus restarts, NOT by 3/s itself; fixed by killing the
REM  orphan + swapping the burned sweep pool for the 4 clean reserves (proxyIps).
REM  History of the rest of this note:
REM  logins tripped a Target RedSky throttle: the 23:54 run read stock fine
REM  (~174 good reads) then went 100%% 403 within ~2.5 min, and every restart
REM  after started already-blocked. One bulk fetch covers all TCINs, so 1.5/s
REM  still checks every ~0.67s (wins land in 0.8-3.6s) at HALF the RedSky load,
REM  so the pool IPs are far less likely to re-tarpit. The burned IPs still need
REM  to REST first (stop the bot ~45 min before restarting). Revert: 3.0.
set TARGET_SWEEPS_PER_SEC=3.0
REM  2026-09-04 ~01:20 RedSky CAPTCHA WALL -- root cause + fix. A real Chrome on the
REM  HOME IP read RedSky 200 (probe) while the SAME browser on every Bright Data
REM  range got 403 + captchaRelativeURL (F5/Shape ATA): the BD ranges were flagged
REM  after two app.py instances ran at once. carts.target.com on BD stayed fine.
REM  So the stock sweep now exits the HOME IP (proxyIps 'proxies' = 2 entries =
REM  2 sweep Chromes, no --proxy-server) and purchases keep their own BD exits
REM  (primary back on 168.158.160.228 so the home IP is sweep-only). If the sweep
REM  ever sees the captcha 403 it backs off x2/x4/x8/x16 (cap ~5s) instead of
REM  hammering, and a single 200 restores full rate (no ProxyState 3h park).
REM  Revert: RESILIENT_HARVEST_VIA_LOCAL_IP=0 + restore 4 BD entries in proxyIps.
REM  2026-09-07 REVERTED: back on the Bright Data sweep pool -- the 16 pre-09-04
REM  IPs are restored in proxyIps after 3.9 days of rest (3.0/s across 16 =
REM  0.19/s per IP). The home-IP sweep (2 sessions) ran 09-04 01:47 -> 09-07
REM  22:30 and read ZERO RedSky 200s (11,050 straight failed ground-truth
REM  reads): the pool's cold profiles were captcha-walled on the home IP too,
REM  so the wall was never IP-only. The captcha is HUMAN Security's (PerimeterX)
REM  "Press & Hold" layer, which Target now runs on top of Shape -- all three
REM  account jars carry _px2/_px3/_pxhd/_pxvid/pxcts on .target.com. Verify the
REM  pool BEFORE a drop with probe_sweep_pool.bat (read-only, real Chrome + BD
REM  IP): want OK-DATA. --- 2026-11-14 BD CANCELLED (all BD IPs dead, closed for cost): the sweep is now on the HOME IP via apps_raw (=1 below). Raw apps_raw read probed 24/24 clean @0.5/s on the home IP this date; the 0/11,050 home failure was the pre-apps_raw WEB channel. proxyIps 'proxies' = EXACTLY 1 entry -> rate cap min(3.0,1*0.5)=0.5/s on the one home IP (2 entries=1.0/s, untested vs the 404 wall). CAVEAT: the pool still gates reads behind a scratch-Chrome homepage cookie-harvest on home (UNPROVEN; 09-04 fresh profiles were 403-walled on home) -- if the pool stays blind the armed trusted-reader (FORCE_TAB_FETCH=auto) takes over on the account browser, which IS proven 200 on home. Keep FRESH_PROFILES=0 (fresh->403 on home, see lines 151/160). Re-arming =0 REQUIRES a live non-home pool first or the sweep goes blind.
set RESILIENT_HARVEST_VIA_LOCAL_IP=1
set RESILIENT_CAPTCHA_BACKOFF=1
REM  2026-09-07 23:05 PROBE VERDICT (probe_sweep_pool.bat, same fresh profile, same
REM  machine): 31.105.228.245 / 31.105.93.225 / 168.158.143.27 -> CAPTCHA;
REM  72.56.171.184 -> OK-DATA twice. The wall is IP-RANGE reputation (HUMAN), not
REM  the device, and most of the pool is still walled. Three pool changes ship
REM  with that: (a) a captcha 403 now parks THAT SESSION for
REM  RESILIENT_CAPTCHA_PARK_S (x2 per repeat, cap x8) instead of slowing the whole
REM  sweep, so the clean IPs keep full cadence and walled ones retest on their
REM  own; (b) the sweep is capped at usable_sessions x RESILIENT_PER_IP_MAX_RPS,
REM  so a lone clean IP is read at 1/s (validated ceiling), never 3/s; (c)
REM  RESILIENT_POOL_FRESH_PROFILES=1 wipes the pool's scratch profiles at launch
REM  (the 09-04 profiles carry the HUMAN ids flagged that night). Every session
REM  walled -> the auto tab-fetch below takes over. grep "[STOCK][RATE]" and
REM  "[STOCK][CAPTCHA-PARK]" after boot. Revert: PARK_S=0 is NOT a kill (floor
REM  60s); pre-09-07 behaviour = RESILIENT_PER_IP_MAX_RPS=0 + FRESH_PROFILES=0.
set RESILIENT_CAPTCHA_PARK_S=1800
REM 2026-09-09 app-channel limiter (soaks through two walled exits): 0.5 reads/s
REM = 293/293 clean for 10 min; 2 reads/s = HTTP 404 "Not Found" on every read
REM after ~166 reads and still blocked >3 min later. Production is ~0.19/s per
REM exit at 3/s over 16; the cap keeps ANY exit under 0.5/s when few are usable
REM (sweep = min(target, usable x cap)). A 404 parks that exit only
REM (RESILIENT_RAW_404_PARK_S base, x2 per repeat, cap x8, reset on a 200). The
REM 404 ban measured on 168.158.143.27: still blocked 39 min after the burst at 1 read
REM per 5 min -> base 900 s (15/30/60/120 min ladder); production never nears the limit.
set RESILIENT_PER_IP_MAX_RPS=0.5
REM 2026-12-16 FX-1216-DECOUPLE: with one home IP the raw stock read uses neither the
REM pool Chrome nor a proxy, yet it stopped whenever that Chrome was refreshing (3-8 s
REM every 30 min, 36 of 36 on 11-18) or crashed. =1 keeps reading; the 0.5/s cap and
REM the captcha / 404 parks are unchanged. Only acts with RESILIENT_HARVEST_VIA_LOCAL_IP=1
REM and RESILIENT_REDSKY_CHANNEL=apps_raw. Kill: set it to 0.
set RESILIENT_RAW_DECOUPLED=1
set RESILIENT_RAW_404_PARK_S=900
REM 2026-09-09 THE DETECTION FIX. RESILIENT_REDSKY_CHANNEL=apps_raw reads the
REM mobile-app RedSky aggregation (/v1/apps/tcin_product_list_v2) as RAW HTTP
REM through each sweep session's forwarder with the app header set, instead of
REM the in-page web fetch HUMAN captcha-walls on the Bright Data prefixes.
REM Probe 2026-09-09 19:3x through the walled exit 31.105.228.245: web = 403
REM captcha, apps_raw = HTTP 200 product data. Same parser shape. The pool
REM Chromes stay up (park/backoff logic is shared); grep "[STOCK STATS]" for
REM 200= climbing and "[STOCK][CAPTCHA-PARK]" staying quiet. Kill: =web.
set RESILIENT_REDSKY_CHANNEL=apps_raw
REM 2026-09-25 post-run (docs/CLAIMS.md C-0925-03): RedSky answered 102 reads
REM with HTTP 206 (partial content) in 17 bursts, 02:10-04:49, up to 95 percent
REM of sweeps; every 206 body was read and thrown away, so its shape is
REM unknown. =1 logs ONE rate-limited [STOCK][206] line a minute: RedSky's
REM errors and which TCINs came back complete, absent or incomplete. LOG ONLY:
REM the read still counts as failed and nothing is ingested. grep STOCK][206.
REM Kill: set it to 0.
set RESILIENT_206_LOG=1
REM 2026-10-14 FX-1014-206ALIVE: a 206 is RedSky answering, so the monitor session is
REM alive -- it no longer counts toward the crash threshold (a 206 storm plus one timeout
REM could recycle a working session, 10-05 critic). Still read as failed, nothing
REM ingested. Kill: set RESILIENT_206_NOT_ERROR=0
set RESILIENT_206_NOT_ERROR=1
REM 2026-10-05 post-run (wf_9651193b-efc), both LOG ONLY, nothing ingested or fired:
REM  RESILIENT_STATUS_LOG=1  one [STOCK STATUS] line per change of a TCIN's shipping
REM   status / relationship code / services present / loyalty status (first sighting
REM   included), plus [STOCK] SELLABLE-PARSED-OOS when Target says IN_STOCK or
REM   PRE_ORDER_SELLABLE and our parser says out of stock, with the rule that said
REM   no. On 10-05 the binder 1010892074 had ONE status line all night, so whether
REM   it ever went sellable could not be told. Kill: set it to 0.
REM  RESILIENT_206_INGEST=shadow  02:00-03:34 on 10-05 RedSky answered 73.3 percent
REM   of sweeps with HTTP 206 whose bodies held the stock fields for 17 of 17 TCINs,
REM   and we threw them away. Shadow parses the usable part of each 206 and logs one
REM   [STOCK][206-SHADOW] line a minute: how often it agrees with a 200 read of the
REM   same TCIN under 2 s old. It never fires a purchase or changes stock state.
REM   Agreement must be measured before any real 206 ingest. Kill: set it to 0.
set RESILIENT_STATUS_LOG=1
set RESILIENT_206_INGEST=shadow
REM 2026-09-25 L3 (log-only): one [STOCK][FLIP] line per out-of-stock to in-stock
REM read, with the read's epoch-ms stamp (read_ms), the last out-of-stock read
REM (last_oos_ms) and RedSky's raw ATP / purchase-limit fields. Every edge
REM admission since September was a first-volley shot, and the in-stock read had
REM only a whole-second stamp, so whether faster detection buys admissions could
REM not be measured. Written after every dispatch callback; at most 50 lines per
REM TCIN per run. grep STOCK][FLIP. Kill: set it to 0.
set RESILIENT_FLIP_LOG=1
REM 2026-09-15: home-IP CANARY OFF. _canary_loop is raw urllib from the HOME IP
REM (primary's purchase exit) every 30 s with a mismatched TLS/UA -- the exact
REM bot-shaped hit HUMAN/Shape score -- and its 403-only self-retire never fires
REM now that Target answers HTTP 435 (run_20260914: ~1,700 rejections / 62 OKs,
REM zero signal; the cloak theory it guards was refuted 06-09). The app-channel
REM pool + ground-truth cache-bust (still ON) are the detectors. Re-enable: =1.
set STOCK_CANARY=0

REM 2026-09-09 audit of run_20260907: FRESH_PROFILES=1 did NOT help -- all 16 fresh
REM sessions were captcha-walled within 3.5 min of boot (~33 reads each), the pool
REM was blind 94% of 19 h, and the only recovery (4 sessions, 14:51-15:26, 98%
REM 200s) came with profiles just as fresh. Persistent profiles at least let the
REM HUMAN cookies age. Reads now go through the app channel anyway (below).
set RESILIENT_POOL_FRESH_PROFILES=0
REM  get_page budget for the trusted-browser tab-fetch (was a hard 3s: 30,012
REM  timeouts 09-04..09-07 on the loop shared with the sweep).
set RESILIENT_TAB_FETCH_TIMEOUT_S=8
REM  2026-09-04 ~01:40 RedSky captcha ROOT CAUSE isolated with 3 read-only probes:
REM  account profile on HOME IP -> 200; FRESH profile on home IP -> 403 captcha;
REM  fresh profile + injected trust cookies -> still 403. The device is F5-flagged so
REM  only a browser that EARNED a valid Akamai _abck (the logged-in purchase profiles)
REM  reads RedSky; cold pool profiles can't. And the trusted tab-fetch reader was
REM  SKIPPED whenever the resilient pool is active -> the bot was fully blind. This
REM  flag re-enables the tab-fetch (a live worker's account browser) IN resilient mode
REM  and polls every 4-8s. That is the detector tonight; the pool stays up (with the
REM  captcha backoff) and self-revives if the F5 flag decays. Revert: =0.
REM  2026-09-07: =auto -- the trusted-browser read is a FALLBACK only. It engages
REM  when the BD pool has produced no RedSky 200 for RESILIENT_TAB_FETCH_BLIND_S
REM  seconds (also covers a slow boot) and switches itself off on the pool's
REM  next 200. With a healthy pool it adds nothing but CDP contention on the
REM  primary account's tab (09-04..09-07: 30,012 x 3s get_page timeouts, 4,567
REM  empty reads). =1 forces it on (09-04 emergency behaviour), =0 never.
set RESILIENT_FORCE_TAB_FETCH=auto
set RESILIENT_TAB_FETCH_BLIND_S=180
REM 2026-09-09: a HUMAN captcha on the TRUSTED account browser parks that reader
REM (protects the purchase account). 0 = never park.
set RESILIENT_TRUSTED_READER_PARK_S=600
REM 2026-09-09: home-IP reader cadence. The trusted-browser reader (now the
REM PRIMARY detector since the BD sweep is HUMAN-walled) polled every 4-8s -
REM too slow: wins land 0.4-3.7s after a flip and hot SKUs sell <60s, so an 8s
REM poll misses the wave-first window (the only shot type that converts, 32.6%
REM vs 0.9% re-POSTs). One bulk fetch covers all ~19 TCINs, so ~1-2s catches the
REM flip in time and stays inside the vendor-safe 1000-4000ms monitor band.
REM Widen toward 4s if the home IP ever shows an interaction-burst flag.
REM 2026-09-09 CORRECTION: this reader had NEVER returned a verdict (its async
REM fetch was evaluated without await_promise -> "no result" on all 3,424 reads
REM 09-07/08 and 4,567 on 09-04..07). Now fixed. The home-IP account browser
REM tolerated ~200 reads/h (18 s cadence, 3,550 reads, no Press & Hold) on 09-07;
REM 1-2 s would be 10x that on the PRIMARY purchase account, so 3-5 s until the
REM home IP's HUMAN budget is measured. It only runs while the pool is blind.
set RESILIENT_READ_CADENCE_MIN_S=3.0
set RESILIENT_READ_CADENCE_MAX_S=5.0
REM  2026-09-07 HUMAN Security (PerimeterX) "Press & Hold" GUARD. Target runs
REM  HUMAN's sensor on the storefront in addition to Shape; when an account
REM  browser's trust score drops, the /account nav (sentinel rung 1) renders the
REM  Press & Hold interstitial. Before this guard the ladder read that page as a
REM  dead session and escalated: Chrome restart -> full sign-out -> scripted
REM  relogin (Shape-burned: "username did NOT advance" 0/12 on 09-06..09-07) ->
REM  jar left GUEST. That is how business + alt-1 died mid-run this week. Now
REM  the ladder takes a READ-ONLY DOM snapshot after a failed nav; a challenge
REM  page parks the heavy rungs for TARGET_PX_CHALLENGE_PARK_S, writes
REM  [PX-CHALLENGE] + [AUTH_CRITICAL] to logs\error_log.txt and leaves the
REM  widget on screen for a PERSON to press; the cheap token check clears the
REM  park on recovery. No automated solving. Kill-switch: TARGET_PX_CHALLENGE_GUARD=0
set TARGET_PX_CHALLENGE_GUARD=1
set TARGET_PX_CHALLENGE_PARK_S=300

REM ---------------------------------------------------------------------------
REM  Fingerprint kill-switch (2026-06-24 incident).
REM  account_identity spoofs a STALE Chrome build (130 vs the real 149 on this
REM  box) and even macOS-on-Windows for some accounts. That incoherent identity
REM  is flagged by Target's Shape on BOTH surfaces: it BLOCKED credential logins
REM  (business + alt-1 died to "Something went wrong" / "password did NOT
REM  advance") and is unproven (= risky) on add-to-cart. Until account_identity
REM  is rebuilt coherent (pin to the real Chrome major + host OS, drop the
REM  canvas/navigator tampering), run with the REAL browser identity everywhere:
REM    - relogin: skip the spoof AND log in on the clean HOME IP (a BD IP + spoof
REM      is what Shape rejects on the login endpoint).
REM    - app.py purchase tabs: skip the spoof (TARGET_APPLY_FINGERPRINT=0).
REM  Purchase EXIT IPs are unaffected ? app.py still reads each account's BD IP
REM  from config/target_accounts.json (proxy_url). Trade-off: with the spoof off
REM  all accounts share the real device fingerprint + log in from the home IP,
REM  so per-account isolation now rests on profile + session + purchase-IP +
REM  card/address. Rollback (re-enable spoof): delete these three SET lines.
REM  2026-07-12: account_identity rebuilt COHERENT (real Chrome 150 + Windows), so
REM  per-account fingerprints are now SAFE and ON ? validated: alt-1/primary/business
REM  all logged in clean on the HOME IP with the coherent FP. Distinct coherent devices
REM  are the strongest un-linker for multi-accounting (F5 research: device canvas/WebGL
REM  fingerprint is the top cross-account linker, survives IP rotation + cache clear).
REM  LOGIN stays on the HOME IP (RELOGIN_SKIP_PROXY=1): BD-IP login is Shape-blocked
REM  ("password did NOT advance") regardless of fingerprint ? re-confirmed 2026-07-12.
REM  Purchase still exits each account's own BD IP. Rollback to shared-real-identity:
REM  set RELOGIN_SKIP_FINGERPRINT=1 and TARGET_APPLY_FINGERPRINT=0.
set RELOGIN_SKIP_FINGERPRINT=0
set RELOGIN_SKIP_PROXY=1
set TARGET_APPLY_FINGERPRINT=1
REM 2026-09-08: the JS fingerprint spoof (getImageData + navigator defineProperty
REM overrides injected via add_script_to_evaluate_on_new_document) is DEFAULT OFF
REM in code now - a detectable prototype-tamper tell (toString != native) that F5
REM Shape and HUMAN/PerimeterX both look for, and it never unlinked the accounts
REM (they collide on WebGL/canvas/audio regardless). The CDP UA/timezone/locale/
REM viewport overrides (which _px3's UA-signature and login rely on) stay ON via
REM TARGET_APPLY_FINGERPRINT=1 above. Restore the JS spoof (pre-09-08): =1.
set TARGET_SPOOF_JS=0
REM 2026-09-13 UA coherence (docs/FAILURES.md 2026-09-13): with APPLY_FINGERPRINT=1
REM  the purchase tab got a CDP User-Agent override carrying a FULL-version UA
REM  ("Chrome/152.0.7977.82" -- real Chrome 101+ only ever sends "152.0.0.0") and a
REM  brand list without the GREASE entry, while the harvest + warmup tabs (new tabs,
REM  never overridden) sent the real reduced UA + "Not?A_Brand";v="24" -- so the
REM  banked sensor was minted under one UA and replayed under another, and the
REM  pinned build had drifted again (.82 pinned, .84 installed). engine = no UA/brand
REM  override at all (tz/locale/viewport overrides stay); the identity's build now
REM  auto-tracks the installed Chrome (TARGET_UA_AUTODETECT=0 pins the list again).
REM  hand_login_all.bat sets the SAME mode so the jars mint under the same UA --
REM  keep the two bats in sync. Rollback: set TARGET_UA_MODE=legacy.
set TARGET_UA_MODE=engine
REM fp-chromium: engine-level distinct device per account on the PURCHASE side only (login stays real Chrome via RELOGIN_SKIP_PROXY). Master switch is set BELOW (09-03: OFF).
REM  2026-08-21 A/B (post-mortem in docs/FAILURES.md 08-21): every win in history
REM  (07-24/07-28/07-31/08-04) was on REAL Chrome + the real profile; every drop
REM  since fp-chromium shipped 08-11 went 0-for. Keep ONE identity on the proven
REM  real-Chrome config as the control while the other two stay on fp-chromium.
REM  business = control (the only 4-for-4 real-Chrome night, 08-04; it needs a
REM  hand-login anyway). Judge the night by per-identity ATC composition (grep
REM  "ident=" on the chain-done / ATC fetch lines), not by orders alone.
REM  Rollback to all-fp: set TARGET_FP_CHROMIUM_SKIP=   (empty). Full revert to the
REM  pre-08-11 winning config for ALL three: set TARGET_FP_CHROMIUM=0.
REM  2026-09-03 (pre-drop check for the 09-04 restock): A/B VERDICT after 3 nights
REM  (08-21/08-26/08-28) -- on the contested hot-SKU gate the fp-chromium pair
REM  passed Shape 0/318 shots while business (real Chrome) passed 9/146
REM  (Fisher p=2.5e-5; IP-range confounded, see FAILURES.md 08-28). Every order
REM  in history came from real Chrome; the fp engine is also ungoogled-Chromium
REM  148, four majors behind the real 152, and never reached even the demand
REM  throttle. So tonight ALL THREE run real Chrome + their real profiles (the
REM  07-24..08-04 winning config) and the IP axis is tested instead:
REM  primary = HOME IP (proxy_url emptied in config	arget_accounts.json; was
REM  168.158.160.228), business = 31.98.158.87, alt-1 = 168.158.32.64. Judge by
REM  per-identity P(401 | not edge-429) via grep "ident=" / [ATC_RESP].
REM  Rollback to the 08-21 A/B: set TARGET_FP_CHROMIUM=1 (SKIP line below still
REM  names business as the real-Chrome control) and restore primary's proxy_url.
set TARGET_FP_CHROMIUM=0
set TARGET_FP_CHROMIUM_SKIP=business
REM  Optional: rotate the fp-chromium device nightly by mixing a salt into the
REM  seed (e.g. set TARGET_FP_SEED_SALT=%DATE:~-4%%DATE:~4,2%%DATE:~7,2%). Left
REM  EMPTY on purpose so the A/B changes ONE variable (browser) per identity.
set TARGET_FP_SEED_SALT=

REM Force REAL-PURCHASE mode. app.py places real orders unless TEST_MODE=true;
REM pinned to false here so a stray TEST_MODE=true left in the environment
REM cannot silently turn an unattended live run into a no-op (zero orders).
set "TEST_MODE=false"

REM ---------------------------------------------------------------------------
REM  Purchase retry tuning (2026-06-30 drop fix).
REM  Wall B that morning = an ATC-level 429 demand-throttle: a worker fired 24
REM  ATC shots (all instant 429) then QUIT at the default 24-attempt cap with
REM  ~38s of in-stock budget STILL LEFT (deadline_hit=False). Raise the cap so
REM  the 110s TARGET_RETRY_WHILE_IN_STOCK_BUDGET_S window is the binding limit,
REM  not the attempt count. Pre-ATC 429s are provably pre-submit ? cannot double-buy.
REM  Wall A (checkout "busy" / RESERVATION_FAILURE) is handled by the new
REM  checkout_busy_retryable path; kill-switch: set TARGET_RETRY_CHECKOUT_BUSY=0.
set TARGET_RETRY_WHILE_IN_STOCK_MAX=40
REM  2026-11-05 STALE DOCTRINE NOTE (era-bound to ~Aug 2026; adversarially verified in
REM  wf_01563dbe-d1b, claims C2/C3; see memory project_detection_vs_demand). The
REM  '0-for-1,865 lottery all-time', 'every order from a 401-dominated window' and
REM  'SHOT COUNT is the only lever' claims below NO LONGER HOLD: over 5 shot-bearing
REM  nights 10-02..10-29 (n=2,355 shots) 98.8 percent died at the per-TCIN empty-body
REM  edge demand limiter and only 0.30 percent at the Shape identity wall; 10-01 and
REM  10-29 carted THROUGH the same lottery. Do NOT re-introduce volume spray off this.
REM  2026-08-26 adaptive edge-lottery cadence (08-26 post-mortem: 1011960739 restock
REM  02:51, ~60-75s window, 85 shots/0x2xx at ~4s cadence). Cross-log census verdict:
REM  lottery (empty-429) windows are 0-for-1,865 tickets ALL-TIME; every order ever came
REM  from a 401-dominated regular-SKU window, almost always shot #1 (bot already fires
REM  shot #1 in 0.8s). This knob packs ~50%% more tickets into an empty-429 window by
REM  tightening the inter-attempt sleep ONLY while the last attempt was an empty-body
REM  429 (gate_kind=edge); 401/DCO keep the proven 2.5/3.5s. Honest label: census EV of
REM  the extra tickets ~= 0 on hyped SKUs -- this is a doctrine bet (ticket count is the
REM  only lever there), not an evidenced converter. Research: vendor tested-safe band
REM  1000-4000ms, ~1s/IP ban floor (help.refractbot.com/modules/target); 2.0 stays >=2x
REM  the floor. Rollback (exact prior behaviour): set both EDGE knobs to 2.5 / 3.5.
set TARGET_ATC_EDGE429_RETRY_DELAY_MIN=2.0
set TARGET_ATC_EDGE429_RETRY_DELAY_MAX=3.0
REM  2026-08-26 Tgt-Cart-Error-Key capture on ATC responses (the 08-21 open item; CORS
REM  hides the header from page JS). Log-only [ATC_RESP] status= tgt-cart-error-key=
REM  line per ATC POST response via CDP response-stage interception -- next lottery
REM  window finally tells demand-throttle from identity-block. Continue-exactly-once
REM  per the 07-23 leak rule; capture never blocks or mutates the response.
REM  Kill-switch: set TARGET_ATC_RESPONSE_HEADER_CAPTURE=0
set TARGET_ATC_RESPONSE_HEADER_CAPTURE=1
REM  2026-09-30 ATC_RESP_HDRS: one more log-only line per ATC POST response with
REM  EVERY response header, sorted (main tab: all; warmup: 401 only, first 20 per
REM  account). It answers: does the hot-item 429 carry Retry-After or rate-limit
REM  headers, which layer sends it, and what a keyless 401 is on the wire.
REM  Set-Cookie values are never printed (names only). Built before the response
REM  is continued, printed after; no await; continue-exactly-once holds.
REM  Offline: test_dx_logs 24 checks, 4 mutations. Kill-switch: set it to 0.
set TARGET_ATC_RESP_HDRS=1
REM  2026-09-21 tab label on [ATC_RESP]. The interceptor label was printed but
REM  NOT passed to logger.info, so package.log could not tell a real shot from
REM  the warmup heartbeat. Measured across two nights: 138 main vs 5,144 warmup,
REM  so any shot-volume number read off [ATC_RESP] was inflated up to some 40x.
REM  Appends tab=NAME selftest=on/off at the TAIL only, after envoy_ms, so the
REM  historic prefix and the url=cart_items envoy_ms= adjacency both survive for
REM  the six analysis parsers that anchor on them.
REM  Kill-switch: set TARGET_ATC_RESP_LABEL=0  (byte-identical to before)
set TARGET_ATC_RESP_LABEL=1
REM ---------------------------------------------------------------------------
REM  ATC gate-wall circuit breaker (2026-08-09, run_20260806_234205.log audit).
REM  The 08-06->07 restock went 0-for-0: all 3 identities hit a Shape Device ID+
REM  wall at add-to-cart (~2,960 adds, 0 carts; 429 DCO_RATE_LIMITED hardening to
REM  401 _ERR_AUTH_DENIED as the night wore on). Device ID+ is hardware-anchored
REM  (docs/RETAILERS/target.md) so all 3 identities on this one machine share the
REM  score, and continuing to hammer ACCELERATES the block. This breaker counts
REM  CONSECUTIVE gate-denials per identity+TCIN and, past STREAK_LIMIT, arms the
REM  existing per-TCIN throttle so the retry loop stops storming the wall
REM  (~40 shots/window -> ~1 probe/COOLDOWN). FAIL-SAFE: any successful add resets
REM  it instantly, so a winning night never trips (07-31 7/7, 08-04 4/8 both had
REM  2xx). Costs nothing on a 0-for night. Validated: tests/test_atc_gate_breaker.py.
REM  Kill-switch: set TARGET_ATC_GATE_BREAKER=0. Tune: STREAK_LIMIT / COOLDOWN_S.
REM
REM  2026-08-18 LOOSENED (streak 8->20, cooldown 120->45s; user decision after
REM  the 3rd straight breaker-era hot-SKU 0-for). Rationale: every hot-SKU drop
REM  since the breaker shipped 08-09 (08-11/08-14/08-18) went 0-for, while every
REM  pre-breaker win did a full storm. The forensic reframe (see FAILURES.md
REM  08-18 + docs/RETAILERS/target.md "Hot-SKU ATC Wall"): the 85% dominant wall
REM  is a GLOBAL edge demand-lottery that hits humans too -- against it, SHOT
REM  COUNT is the only lever; the breaker was sacrificing tickets to protect the
REM  2026-11-05: 'SHOT COUNT is the only lever' is STALE here -- see the staleness note
REM  at the TARGET_ATC_EDGE429 block above and memory project_detection_vs_demand.
REM  minority 15% hard-401 identity-hardening. Decisive datum: our ONLY 3
REM  non-first-shot wins (07-14/07-21/07-31) needed 21/21/24 consecutive ATC
REM  attempts before the 201 -- the streak-8 cutoff structurally PREVENTS that
REM  exact persistence pattern. And fp-chromium (08-11) split this desktop into
REM  3 distinct devices, so the "shared device score" the breaker guarded is
REM  largely obsolete. 20/45 still brakes a 2,960-add runaway (~3-4x more tickets,
REM  not unlimited). FAIL-SAFE unchanged: any 2xx add resets the streak instantly.
REM  Rollback to the protective config: STREAK_LIMIT=8, COOLDOWN_S=120.
REM
REM  2026-08-31 OFF (08-28 Phase-2 audit, adversarially verified). The breaker
REM  looped W05 into 45s-cooldown -> 20s-rearm -> throttle-bail -> 1 escaping
REM  401/identity/60s: cadence 48/min -> 3.2/min for 18 min of live stock,
REM  ~980 forgone shots across W05/W06/W07 (W07 opened pre-armed off W06's
REM  carried streak). Its premise is dead: 245 arms in 9 runs, 0 ever followed
REM  by a 2xx; the hot-SKU 401 re-forms in ~45-95s at ANY cadence (401 on shot
REM  #1 after 65 min idle) and resting never lowered it; the calm-TCIN
REM  heartbeat 401 rate was flat pre/post-arm. Nothing measurable is being
REM  protected; the only measured effect is the shot cut. Code default is now
REM  OFF too (purchase_executor.py). Re-enable for experiments: =1.
set TARGET_ATC_GATE_BREAKER=0
set TARGET_ATC_GATE_STREAK_LIMIT=20
set TARGET_ATC_GATE_COOLDOWN_S=45
REM  2026-08-21 post-mortem: the breaker armed at 03:14:39 on a streak that was
REM  53/62 EMPTY-body 429s (the edge demand lottery that hits humans too), cut
REM  the only 12.7-min window from ~27 shots/min to ~3, and every probe after
REM  03:19 was a 401 anyway. Winning nights were 63-76% hard-401 and converted
REM  INSIDE those walls (10/11 winners = shot #1 of a fresh race). So only
REM  2026-11-05: the 'winning nights were hard-401-dominated' era-framing is STALE;
REM  recent windows are 98.8 percent edge-429 with r401 at or under 2 percent. See
REM  memory project_detection_vs_demand and the staleness note above.
REM  carts-service denials (401 / DCO-body 429) count now; an empty-body 429 is
REM  neutral. The streak also decays after STREAK_TTL_S so a same-SKU restock
REM  hours later is not one-denial-then-armed. Rollback to 08-09..08-20 counting:
REM  set TARGET_ATC_GATE_COUNT_EDGE_429=1 ; no decay: TARGET_ATC_GATE_STREAK_TTL_S=0
set TARGET_ATC_GATE_COUNT_EDGE_429=0
set TARGET_ATC_GATE_STREAK_TTL_S=600

REM ---------------------------------------------------------------------------
REM  In-place checkout re-shoot (2026-07-17 drop fix). That drop went 0-for: the
REM  ATC succeeded 3x (HTTP 201, item in cart) but every checkout POST was 429
REM  FAST_SELLING_ITEM_RATE_LIMIT_EXCEPTION (10 that night vs 3 on the 07-14 win).
REM  On a checkout 429/424 the item is still in the cart and NO order committed, so
REM  the executor now re-fires the place-order POST IN PLACE N times (fresh Shape +
REM  ~3s spacing) before clearing the cart and re-racing the ATC wall, which wasted
REM  the rare 201. Double-buy-safe: re-shoots ONLY while status stays 429/424 and
REM  stops the instant an order_id lands. Validated: tests/test_checkout_inplace_reshoot.py
REM  (8/8, no browser). Kill-switch: set TARGET_CHECKOUT_INPLACE_RETRY_N=0.
set TARGET_CHECKOUT_INPLACE_RETRY_N=4
REM ---------------------------------------------------------------------------
REM  CHECKOUT FAST LANE (2026-07-21 post-mortem, run_20260720_231634.log).
REM  THE measurement that explains 0-for-9: on wave 2 the ATC returned HTTP 201
REM  at t=0.92s, but the first place-order POST did not leave until t=3.4s -- and
REM  Target answered that clean first shot 429 RESERVATION_FAILURE. The 2.5s in
REM  between was tab.get("/checkout/start") (1.45s) plus the DOM poll for the
REM  Place Order button (0.87s). Pure dead time, and the inventory reservation
REM  died inside it. Every wave paid it: ATC->shot#1 measured 2.4 / 2.8 / 3.0 /
REM  3.3 / 3.6 / 3.9 / 4.1 / 5.0 / 10.1 seconds.
REM  The nav was never load-bearing -- it existed so the cart hydrates
REM  server-side first, and that hydration IS pre_checkout, which the old code
REM  fired FIRE-AND-FORGET just before navigating. (The 2026-05-07 attempt to
REM  drop the nav failed with 424 CART_COMPARISION_FAILURE_ERROR precisely
REM  because it raced that un-awaited pre_checkout.)
REM  The executor now runs ATC -> AWAIT pre_checkout -> place-order as ONE
REM  in-browser fetch chain, no navigation and no CDP round-trip between steps:
REM  ~0.85s from trigger to committed order instead of ~3.4s.
REM  Safety: a 2xx is treated as a committed order and never re-shot; a
REM  fired-but-no-response POST bails terminal (never retried); and the chain
REM  refuses to fire the place-order POST at all unless the ATC returned 201,
REM  pre_checkout returned 2xx, and every cart item is our TCIN. Skipped
REM  entirely while the CVV latch is on (that shot is a guaranteed 400).
REM  2026-10-19 note: with TARGET_HELD_LINE_FLIP_STRIKE=1 a held line also fires the chain on a
REM  400 MAX_PURCHASE strike, see that flag's own block further down.
REM  Validated: tests	est_fast_lane_checkout.py (37/37, incl. the chain's real
REM  JS run under node with a stubbed fetch). Requires TARGET_API_PLACE_ORDER,
REM  which app.py already defaults to true.
REM  Kill-switch (exact pre-07-21 nav behavior): set TARGET_FAST_LANE=0
set TARGET_FAST_LANE=1

REM  In-lane CVV (Endpoint 8, 2026-07-28). The 07-28 drop lost a won cart to
REM  400 MISSING_CREDIT_CARD_CVV on alt-1 (3rd night in a row for that account)
REM  while the DOM CVV modal's own network call was captured live on BOTH 07-24
REM  and 07-28 -- byte-identical: PUT /checkout_payments/v1/payment_instructions/
REM  {id} with {"card_details":{"cvv":..},"cart_id":..,"payment_type":"CARD",
REM  "wallet_mode":"NONE"} and no Shape headers. The fast lane now fires that
REM  PUT itself: latched accounts pre-PUT before the first shot (the lane is no
REM  longer disabled by the latch), unlatched accounts recover a po=400 with
REM  PUT + one re-shoot in the same chain. CVV comes from the per-account
REM  "cvv" field in config\target_accounts.json (all 3 verified present).
REM  Kill-switch (pre-07-28: latch disables the lane): set TARGET_FAST_LANE_CVV=0
set TARGET_FAST_LANE_CVV=1

REM  Do not re-shoot into Target's fast-selling limiter. The 07-17 fix above
REM  added the in-place re-shoot loop because FAST_SELLING killed that drop; the
REM  07-21 log then measured what re-shooting actually achieves. FAST_SELLING_
REM  ITEM_RATE_LIMIT_EXCEPTION answered 0 of ~20 re-shoots that night, and never
REM  once appeared on the FIRST checkout POST of a wave -- it only ever showed up
REM  from shot #2 onward. The loop was feeding the very limiter blocking it.
REM  Two minutes of quiet cleared it on its own (wave 6 got a clean first shot).
REM  So on FAST_SELLING the executor now backs off for this many seconds instead
REM  of re-shooting; every other 429/424 keeps the 07-17 behavior unchanged.
REM  Kill-switch (never back off, pre-07-21): set TARGET_FAST_SELLING_COOLDOWN_S=0
set TARGET_FAST_SELLING_COOLDOWN_S=45
REM 2026-10-14 C-1014-15: the FAST_SELLING back-off above was kept per ACCOUNT, so a
REM place-order FAST_SELLING on one item pushed this account's next shot on ANOTHER item off
REM the fast lane onto the legacy path, whose pre-shot hold then waited out the first item's
REM window before the new cart's first place-order. FAST_SELLING is Target's per-item
REM throttle: with =1 the back-off applies to that item only. grep [THROTTLE].
REM Kill: set TARGET_FAST_SELLING_COOLDOWN_PER_TCIN=0
set TARGET_FAST_SELLING_COOLDOWN_PER_TCIN=1

REM 2026-10-14 FX-1014-EGRESS (EXP-1002-NET, the second clean network): the named
REM account's purchase Chrome exits through another network adapter instead of the home
REM line. Home = "Ethernet 2"; the "Wi-Fi" adapter is free. To use it: connect this PC's
REM Wi-Fi to a phone hotspot BEFORE the bot starts. Not connected (or only a 169.254
REM address) = alt-1 stays on the home IP exactly as before, with an [EGRESS] WARN line.
REM A failed bind mid-run FAILS that connection (no home fallback since 22:4x 10-14, see
REM below; TARGET_ACCOUNT_EGRESS_FALLBACK_HOME=1 re-enables it at a money risk).
REM Proof in logs\forwarder.log: "[EGRESS] W3/alt-1: public IP via ... = X; home = Y".
REM Logins still go out the home IP. Kill: set TARGET_ACCOUNT_EGRESS_BIND=
REM 2026-10-14 22:3x NOT ARMED -- pre-arming verifier (opus) REFUTED E2 + E3 open:
REM  (1) fallback_home + Chrome's silent resend of a request on a dying reused
REM      connection could re-send a committed place-order over home, get a non-2xx,
REM      and pass the "provably no order" guard -> second order (NOT ESTABLISHED, so
REM      not safe); (2) the Wi-Fi interface metric equals Ethernet's (25): joining a
REM      hotspot could move the DEFAULT route of every account + the monitor; (3) the
REM      account becomes "proxied" for TARGET_CHROME_MAX_AGE_S (35 min relaunches);
REM      (4) a dead-but-associated hotspot costs a 10 s dial per connection.
REM  Fix list in CURRENT_STATE (FX-1014-EGRESS) before this is ever set.
REM  22:5x: (1) fallback now OFF by default; (2) the bot now REFUSES the bind unless the
REM  egress adapter has its own default route ranking strictly behind home -- one-time
REM  fix: admin PowerShell tools\ops\hotspot_egress_setup.ps1 (Wi-Fi metric 100);
REM  (4) bound dials give up after 4 s (TARGET_ACCOUNT_EGRESS_CONNECT_S). (3) kept on
REM  purpose (the old wedge's cause is unknown and this path uses the same forwarder).
set TARGET_ACCOUNT_EGRESS_BIND=

REM  HOLD the won cart through that cooldown (2026-07-28). That drop won 4 carts
REM  and cleared every one after a FAST_SELLING/post-FS rejection, then re-raced
REM  the ATC wall 0-for-~250. The cart is strictly more valuable than a re-race:
REM  the executor now sits out the cooldown IN PLACE (cart intact, on /checkout)
REM  and lets the in-place re-shoot loop fire into the reopened window. A second
REM  FS rejection still stops it (one hold, bounded); capped by HOLD_MAX_S well
REM  under the manager's 140s coroutine guard.
REM  Validated: tests	est_checkout_inplace_reshoot.py + test_fast_lane_checkout.py.
REM  Kill-switch (07-21 clear+re-race): set TARGET_FAST_SELLING_HOLD_CART=0
set TARGET_FAST_SELLING_HOLD_CART=1
set TARGET_FAST_SELLING_HOLD_MAX_S=75
REM  2026-09-11 (09-11 drop 0-for): the only ATC 201 of the drop was held once,
REM  re-shot once, hit FAST_SELLING again and was CLEARED while the item stayed in
REM  stock 11+ min. Re-hold the WON cart up to N cycles inside a wall-clock budget
REM  (must stay under the manager 150 s future). Kill-switch (exact prior, one hold):
REM  set TARGET_FAST_SELLING_HOLD_CYCLES=1
REM  WON-CART RIDE (2026-09-11): with TARGET_WON_CART_RIDE=1 the manager extends its 150 s
REM  future wait (up to RIDE_MAX_S) ONLY while the executor is holding a live won cart, and
REM  the 200 s force-complete respects it, so the hold can ride ~6 x 45 s. "Keep submitting
REM  and let it ride." Kill-switch: set TARGET_WON_CART_RIDE=0 (holds then clamp to 80 s).
set TARGET_WON_CART_RIDE=1
REM  2026-10-14 RIDE-TO-OOS: kept at 300 on purpose. A won-cart call holds its TCIN for
REM  the other accounts until it returns, so 900 would have locked them out ~13 min per
REM  call - pre-arming verifier. Each call rides ~4 min; the held re-entry carries the
REM  same cart on, uncapped while live, to the TTL below.
set TARGET_WON_CART_RIDE_MAX_S=300
set TARGET_FAST_SELLING_HOLD_CYCLES=6
set TARGET_FAST_SELLING_HOLD_TOTAL_S=270

REM ---------------------------------------------------------------------------
REM  CDP-backpressure guard (2026-07-20). Overnight 07-19 the session sentinel
REM  destroyed and relaunched a HEALTHY Chrome 23 times (9 primary / 8 business /
REM  6 alt-1). Cause: the warmup tabs run persistent CDP Fetch interceptors, so a
REM  warmup /cart nav floods the single CDP websocket and the idle main-tab probe
REM  `evaluate("true")` queues past its 2s budget -- read as "websocket wedged".
REM  Each false wedge cost ~28s of BLOCKED PURCHASES (the sentinel holds the
REM  executor page lock for its whole ladder) plus the warm Shape header cache.
REM  get_page now re-probes ONCE with a longer budget on its final attempt: a
REM  busy socket answers, a dead one still fails both probes and escalates as
REM  before (~4s later). Validated: tests/test_wedge_recovery_smoke.py (17/17).
REM  Kill-switch (exact pre-07-20 behavior): set TARGET_TAB_HEALTH_SLOW_RETRY_S=0
set TARGET_TAB_HEALTH_SLOW_RETRY_S=6.0

REM ---------------------------------------------------------------------------
REM  CDP WEDGE mitigations (2026-09-10). The run_20260910 soak (18 h) settled the
REM  open wedge question: the [WEDGE-PROBE] answered in 0-30 ms on 55/59 events
REM  (Chrome's HTTP thread ALIVE while CDP dispatch is DEAD = a browser-side CDP
REM  stall), and it hit ONLY the two PROXIED account Chromes (business/alt-1) on a
REM  ~49-84 min clock (median 69) -- the HOME-IP primary ran the whole 18 h on ONE
REM  launch, clean. The occlusion flag (TARGET_ACCOUNT_OCCLUSION_FIX) WAS applied
REM  and the wedge still fired => that theory is FALSIFIED; the wedge is
REM  proxy-path correlated. Root cause still open, but two flag-gated mitigations
REM  keep the 2 AM drop safe (a Chrome launched ~1 AM is ~60 min old at 2 AM =
REM  squarely in the wedge window):
REM   1) PROACTIVE pre-wedge relaunch: the sentinel relaunches a PROXIED Chrome
REM      once it crosses TARGET_CHROME_MAX_AGE_S (2100 s = 35 min, under
REM      the 49-min earliest onset). A scheduled ~5 s blip at a safe moment beats
REM      a random 70-135 s outage landing on the drop. Never touches the home-IP
REM      primary (proxy_url=None). Runs inside the sentinel drop-guard + mid-
REM      purchase skip, so it can't fire under a shot. Kill: TARGET_CHROME_MAX_AGE_S=0.
REM   2) FAST reactive restart: when the wedge-probe CONFIRMS a genuine CDP stall,
REM      the cookie watchdog restarts on strike 1 instead of waiting out the
REM      3-strike / ~2 extra 60 s cycles. The confirmed-wedge signal already
REM      required evaluate('true') to fail at 2 s AND on the slow re-probe, so it
REM      never fires on a healthy or backpressured tab. Kill: TARGET_WEDGE_FAST_RESTART=0.
REM  Validated offline: tests/test_wedge_recovery_smoke.py + session_sentinel_smoke.
REM  2100 s = 35 min: with the 300 s sentinel tick the relaunch lands by ~40 min,
REM  a ~9 min margin under the 49-min earliest observed wedge onset.
set TARGET_CHROME_MAX_AGE_S=2100
set TARGET_WEDGE_FAST_RESTART=1

REM ---------------------------------------------------------------------------
REM  Background-refill-on-warmup-miss (2026-09-10). run_20260910 left alt-1 with
REM  NO harvester and NO Shape-header refill for the ENTIRE 18 h run: its boot
REM  warmup returned False ("No headers available" -- its BD exit refused the
REM  first dummy POST), so _start_background_refill was never called, and the
REM  resilient path has no re-warm loop to rescue it. alt-1 would enter the drop
REM  with cold cart Shape headers (slow button-click ATC / miss). warm_shape_headers
REM  now starts the SELF-HEALING refill loop (which retries the warmup every
REM  60-90 s AND spawns the real-click harvester) even when the first warmup missed,
REM  as long as the session is alive. Kill: TARGET_REFILL_ON_WARM_MISS=0.
set TARGET_REFILL_ON_WARM_MISS=1

REM  CDP paused-request LEAK guard (2026-07-23). The 07-21->22 run re-scoped the
REM  07-20 "false wedge" verdict: the wedges are REAL and on a rigid clock --
REM  every Chrome's CDP went dead ~70-75 min after ITS OWN launch (primary
REM  01:04 / 02:19 / 03:34 / 04:49 / 06:04 / 07:19, alt-1+business 5 min behind;
REM  22 sentinel destroys, each 3-6 min of blocked purchases on that account,
REM  and the 6s slow re-probe saved 0 of 80 because the socket stays dead for
REM  2.5+ min). Root-cause candidate shipped: the fetch interceptor's dedup
REM  early-return dropped re-paused events (redirect hops re-pause under the
REM  SAME request id; the two warmup tabs' interception-job ids also collide in
REM  the shared dedup set) WITHOUT Fetch.continueRequest -- each one a request
REM  paused forever, accumulating from launch until the browser wedges. The
REM  handler now continues dedup-hit events too (release-only, double-buy-safe)
REM  and logs "dedup hit #N" so tomorrow's log confirms or refutes the theory:
REM  counter climbing + wedges gone = confirmed; counter ~0 + wedges persist =
REM  look elsewhere. Validated: tests\test_cdp_dedup_leak_guard.py (7/7).
REM  Kill-switch (exact pre-07-23 drop-without-continue): set TARGET_CDP_DEDUP_CONTINUE=0
set TARGET_CDP_DEDUP_CONTINUE=1

REM ---------------------------------------------------------------------------
REM  CVV challenge handling (2026-07-21 drop fix). 07-20->21 went 0-for-9 with
REM  NINE clean ATC 201s -- the best add-to-cart night on record (07-14, the only
REM  win, got 2). Every place-order POST that reached Target came back 400
REM  tgt-cart-error-key=MISSING_CREDIT_CARD_CVV: Target now challenges the saved
REM  card, and our API body ({cart_type, channel_id}) carries no CVV, so the fast
REM  path is a GUARANTEED loss. Worse, 5-for-5 the DOM recovery that followed hit
REM  424 RESERVATION_FAILURE -- the ~1.0s the doomed API shot burned was enough to
REM  lose the reservation. The executor now latches the challenge (persisted to
REM  state\cvv_challenge_<account>.flag so it survives this restart wrapper) and
REM  goes DOM-first, where the CVV modal handler answers in ~0.08s.
REM  Kill-switch (always try API first, pre-07-21 behavior): TARGET_CVV_DOM_FIRST=0
REM  Force the latch on before a known drop:                 TARGET_CVV_REQUIRED=1
set TARGET_CVV_DOM_FIRST=1

REM  CVV latch AUTO-UNLATCH (2026-07-23). While latched the API place-order is
REM  skipped entirely, so the latch could never see Target DROP the challenge --
REM  it would keep the fast lane disabled on every future drop until someone
REM  remembered to set TARGET_CVV_REQUIRED=0. Definitive un-latch signal: an
REM  order CONFIRMS via the DOM path and no CVV modal appeared at any point in
REM  that purchase (if CVV were still required the order could not complete
REM  without the modal). Wrong-unlatch cost is bounded + self-healing: the next
REM  wave's API shot pays ~0.9s for a 400 and re-latches. Validated:
REM  tests\test_cvv_auto_unlatch.py. Kill-switch: set TARGET_CVV_AUTO_UNLATCH=0
set TARGET_CVV_AUTO_UNLATCH=1

REM  A RESERVATION_FAILURE renders as Target's generic "busy" copy, so the DOM
REM  loop used to claim it and re-click Place Order into a reservation the server
REM  had already torn down (15 wasted re-clicks x ~1.5s on 07-20->21). Now it
REM  bails immediately so the manager can re-race ATC inside the stock window.
REM  Kill-switch: set TARGET_RESERVATION_BAIL=0
set TARGET_RESERVATION_BAIL=1

REM  ROOT-CAUSE CANDIDATE for the CVV challenge (2026-07-21, HYPOTHESIS).
REM  Target's own help article says CVV re-entry is required when "a shipping
REM  address is updated during checkout". Loading /cart makes Target's page JS
REM  fire PUT /web_checkouts/v1/cart?...field_groups=ADDRESSES... against this
REM  account's cart -- and on 07-20->21 a background warmup /cart nav landed
REM  inside the checkout window, on the same session, immediately before every
REM  400 MISSING_CREDIT_CARD_CVV. A second concurrent cart write from a
REM  background tab is also not something a real shopper does. Warmup tabs now
REM  skip only the NAVIGATION while a purchase is live; the dummy POST still
REM  fires so the Shape ring keeps refilling (same path the routine <90s
REM  warm-tab skip already takes hourly), and force_fresh (ATC-401 recovery
REM  reload) still navigates. Confirm/refute via the cart-PUT body in
REM  logs\api_capture.log. Validated: tests\test_warmup_cart_nav_guard.py (5/5).
REM  Kill-switch: set TARGET_WARMUP_PAUSE_DURING_PURCHASE=0
set TARGET_WARMUP_PAUSE_DURING_PURCHASE=1

REM  Passive capture of Target's OWN CVV submit (PUT checkout_payments/v1/
REM  payment_instructions/<id>) -- the request the DOM path fires after the CVV
REM  modal is confirmed. Pass-through only, never aborts, writes to
REM  logs\api_capture.log. 2026-08-02: TURNED OFF -- the CVV PUT body was
REM  captured on 07-24, 07-28 and 5x on 07-31 (Endpoint 8 shipped AND
REM  live-validated: two alt-1 orders on 07-31 via in-lane pre-PUT cvv put=200),
REM  and the "only during a real checkout" premise proved wrong: warmup-tab
REM  /cart activity logged 10,840 CART_PUTs 24/7 (~11.5MB since 07-21).
REM  Re-enable (true) only to re-capture if Target changes the CVV endpoint.
set TARGET_API_CAPTURE_CHECKOUT_STEPS=false

REM ---------------------------------------------------------------------------
REM  2026-08-02 post-drop-audit fixes (07-31 = 7 orders/14 units; the audit of
REM  the losses + the 68h run shipped five flag-gated guards, all default-ON in
REM  code -- set here explicitly so this file stays the operator's changelog).
REM  1) Evicted-cart fast-bail: after 424 RESERVATION_FAILURE Target empties
REM     the cart server-side (items -> Saved for later); place-orders then 400
REM     with NO tgt-cart-error-key and the page says "no items in your cart" /
REM     "your cart is empty". Late 07-31 waves burned 15-25s each re-clicking
REM     that corpse. Now: terminal bail on the wire signature + a 1/s page-copy
REM     probe, so the manager re-races a FRESH ATC. Kill: TARGET_EMPTY_CART_BAIL=0
set TARGET_EMPTY_CART_BAIL=1
REM  2) Re-shoot re-nav: the 03:44 FS hold kept the won cart 45s, but the SPA
REM     bounced the tab to /cart mid-hold and the re-shoot loop aborted with
REM     ZERO post-hold shots. Now: ONE bounded re-nav to /checkout first.
REM     Kill: TARGET_RESHOOT_RENAV=0
set TARGET_RESHOOT_RENAV=1
REM  3) Level re-arm: resilient mode publishes stock events on OOS->IS flips
REM     ONLY, so a failed wave never re-raced while stock persisted (the two
REM     ~22-min street-date windows got 17-18 min of live stock with zero
REM     shots). Now: failed-but-still-stocked TCINs re-publish every 20s
REM     ('failed' states only -- purchased repeats still need a real flip).
REM     Kill: TARGET_LEVEL_REARM_S=0
REM     2026-08-31: 20 -> 3. The 08-28 audit measured 46 in-window wave
REM     boundaries at median 11.6s lag (the 20s poll quantization), ~130-160
REM     forgone shots/night, and the breaker-era claim of 2,228s inter-wave
REM     dead air was a double-counting artifact (real: ~154s). At 3s the
REM     boundary drops to ~1.5-6.5s; the poll reads in-memory state so the
REM     cost is nil, and the publish->stock-aware-reset->dedup path is
REM     unchanged. Wave-first pauses now come from TARGET_401_PULSE, not from
REM     slow boundaries. Rollback: =20.
set TARGET_LEVEL_REARM_S=3
REM  4) Dead-session park: with a dead login-session + relogin capped, the
REM     sentinel ladder restarted that account's Chrome every 5 min forever
REM     (576 restarts on 08-02) and hammered Target's login surface. Now: park
REM     the heavy rungs 30 min; the cheap token check keeps watching and any
REM     recovery (e.g. manual login) self-clears the park.
REM     Kill: TARGET_SENTINEL_DEAD_SESSION_BACKOFF_S=0
set TARGET_SENTINEL_DEAD_SESSION_BACKOFF_S=1800
REM  5) Cloak-verify backoff: post-drop the cloaking alarm fired every 30s for
REM     62.5h (~67k extra origin fetches) re-confirming the same all-OOS. Now:
REM     confirmed all-OOS widens the origin re-verify 60->300s; any hit or
REM     probe failure restores the sharp 30s. Kill: TARGET_CLOAK_VERIFY_BACKOFF=0
set TARGET_CLOAK_VERIFY_BACKOFF=1
REM ---------------------------------------------------------------------------
REM  2026-08-04 restock audit fixes (commit e718a71d). 4 orders/8 units, ALL on
REM  business; primary+alt-1 won ZERO carts on ~1,800 ATC attempts.
REM  6) Organic ATC fallback: DISABLED 2026-08-07 -- premise FALSIFIED on its first
REM     live test. The 08-04 theory was "Shape locks the REPLAYED-header dispatch
REM     per identity; page-signed fetches stay exempt." The 08-06->07 restock went
REM     0-for-3-accounts (0 carts on ~2,960 ATC), and this fallback fired 1,468x
REM     returning 401/429 EVERY time (zero 2xx) -- the organic page-signed add is
REM     NOT exempt. The warmup dummy POST's 424 only proves the token is valid: it
REM     uses a bogus tcin (81926151), so it never tests a real contested add. The
REM     real gate is per-identity anti-bot/demand on the hot SKU (429 early,
REM     hardening to 401 _ERR_AUTH_DENIED late), hitting injected AND organic adds
REM     alike; the fallback only added failed-add load on the contested SKU.
REM     Re-enable (=1) only if a future test shows organic adds actually pass.
set TARGET_ATC_NATIVE_FALLBACK=0
REM  8) 2026-08-21: ATC-401 repair ladder OFF. On a hot-SKU 401 the ladder fired
REM     2 more ATC writes + a token_refresh mint + an /account page load and
REM     blocked the identity 2.6-9.3s per 401 (08-21: 0/85 mints and 0/103
REM     in-ladder retries converted; the same token READ the cart fine after
REM     every 401). Bail straight to the Error-Delay re-shoot instead (cart-hold
REM     read still runs). Restore the ladder: set TARGET_ATC_401_LADDER=1
set TARGET_ATC_401_LADDER=0
REM     8b) 2026-08-22 safety net for 8): with the ladder off, a GENUINELY dead
REM     write token (07-07 mode) had no in-window repair. The warmup heartbeat's
REM     confirmed-dead repair (dummy POST 401 -> re-probe 401 -> token re-mint on
REM     the SEPARATE warmup tab) now runs during a window too, 300s-throttled and
REM     CONFIRMED-dead-only, so it is inert on a normal Shape-burn 401 (heartbeat
REM     424). Kill-switch: set TARGET_ATC_DEAD_TOKEN_MIDWINDOW_REPAIR=0
REM     2026-10-18 CORRECTION (C-1018-16): 'confirmed dead' = three keyless 401s in a row, which
REM     the Shape verdict ALSO produces (~20 %/probe -> ~0.6 % DEAD per heartbeat); all 30 DEADs on
REM     10-09 / 10-16 were that, not dead tokens. The repair is inert ONLY because
REM     TARGET_TOKEN_KEEPFRESH=0 makes it a no-op (ensure_fresh_access_token returns False).
REM     Never re-arm keep-fresh: each false DEAD would then force a token refresh (09-28 class).
set TARGET_ATC_DEAD_TOKEN_MIDWINDOW_REPAIR=1
REM  9) 2026-08-21: the inter-retry re-warm no longer FORCES a /cart reload: with
REM     force_fresh=True it bypassed the purchase-time /cart guard and fired a
REM     /cart page load + a cart PUT (ADDRESSES = the CVV re-entry trigger) +
REM     a dummy POST between EVERY retry (03:13: 26 navs / 27 PUTs for 30 real
REM     shots). The guard now applies; the dummy POST still refills the Shape
REM     ring. Restore the forced reload: set TARGET_RETRY_FORCE_REWARM=1
set TARGET_RETRY_FORCE_REWARM=0
REM ---------------------------------------------------------------------------
REM  2026-08-31: 08-28 Fri 0-for Phase-2 fix stack (14 windows / 2,680 shots /
REM  0x2xx; multi-agent audit + adversarial verification; FAILURES.md 08-28).
REM  Verified night shape: 84%% empty-429 (global per-TCIN edge limiter) and
REM  100%% of limiter-passing shots died 401 (TCIN-scoped Shape score) -- the
REM  night was unwinnable at our pass rate, but the bot ALSO forfeited ~980
REM  shots to the breaker (now off above) and ~1.0-1.15s per 3.3s retry cycle
REM  to self-inflicted per-retry work. Winning-night forensics (07-31/08-04):
REM  wave-first shots (first shot per identity on a TCIN after a >=15s pause)
REM  converted 32.6%% vs 0.9%% for later re-POSTs -- every order ever was shot
REM  #1-3 of a fresh wave.
REM  10) Retry-path dummy-POST warm OFF: each retry awaited a warmup-tab dummy
REM      cart_items POST (+0.3-0.56s clean, +1.3-2.0s on its ~20%% 401s via the
REM      0.6s/probe re-probe, 17/17 FALSE "dead token" repairs at 4-13s each on
REM      08-28). The ring refills from every real shot's own capture (never <4
REM      unused); injected headers are re-signed in-page anyway (07-10). ~+40%%
REM      tickets/identity and ~25%% less cookie burn (Refract: more cookies =
REM      more flags). Forced re-warm + background refill + sentinel unchanged
REM      (07-07 dead-token net stays). Rollback: set TARGET_RETRY_WARM=1
set TARGET_RETRY_WARM=0
REM  11) Cart-hold read skipped on EMPTY-body 429s only: edge-dropped before
REM      the carts app, cannot silently land (1,526 GETs / 0 hits / 21 runs;
REM      0.19s median each). DCO-body 429s + 401s keep the hold read (silent
REM      lands documented there). Rollback: set TARGET_CART_HOLD_SKIP_EDGE=0
set TARGET_CART_HOLD_SKIP_EDGE=1
REM  12) Shot-#1 proactive Shape-TTL refresh OFF: all 4 firings on 08-28 taxed
REM      a wave's shot #1 (0.2-2.05s, one opened a lazy warmup tab mid-race) --
REM      the exact shots that win. Headers are inert (07-10); zero-header sends
REM      pass the same. Rollback: set TARGET_SHOT_TTL_REFRESH=1
set TARGET_SHOT_TTL_REFRESH=0
REM  13) ATC-level DCO/FAST_SELLING 429 now uses the edge cadence (it is the
REM      same demand-throttle class; auth provably passed). Checkout-level FS
REM      cooldown untouched. Rollback: set TARGET_ATC_DCO_AS_EDGE_CADENCE=0
set TARGET_ATC_DCO_AS_EDGE_CADENCE=1
REM  14) WAVE-FIRST 401 PULSE (the doctrine bet of this stack): after 3
REM      consecutive carts-401s an identity pauses 15-25s IN PLACE OF one
REM      2.5-3.5s sleep, so its next shot re-enters as wave-first (32.6%% vs
REM      0.9%% conversion on 07-31; the 401 is velocity-flat so hammering into
REM      it is ~1%% EV). Edge-429s neither count nor reset the streak -- an
REM      edge-lottery window never accumulates 3 and keeps FULL ticket cadence
REM      (ticket doctrine unchanged there). Rollback: set TARGET_401_PULSE=0
REM      2026-09-17: TARGET_401_PULSE is INERT under TARGET_WAVE_FIRST_ONLY=1
REM      (below): a 401 takes the wave-first cold re-entry first, which also
REM      resets the streak. Superseded by TARGET_IDENTITY_REST (per identity,
REM      across races; built 2026-09-17 in review round R1, NOT armed).
REM      TARGET_401_PULSE itself is kept armed and pinned.
set TARGET_401_PULSE=1
set TARGET_401_PULSE_STREAK=3
set TARGET_401_PULSE_SLEEP_MIN=15
set TARGET_401_PULSE_SLEEP_MAX=25
REM 2026-09-09 CENSUS over every run log since June (21,684 ATC POSTs, 1,609
REM windows, 20 orders): 19/20 orders landed on attempt #1 at t+0 and the 20th was
REM a checkout re-shoot on a cart the first shots had already won; ZERO orders ever
REM came from a re-POSTed ATC (0/13,244 at attempt>=2). Cart rate by attempt:
REM 6.1%% -> 1.4%% -> 0.4%% -> 0.0%% (k=1,2,3-5,6-10). A fresh shot fired after >=5 prior
REM shots on the TCIN within 120 s went 0-for-438 vs 10%% cold. On hyped SKUs the
REM 429 share climbed 30%% -> 90%% by shot 3-5 (ERR_A2C_TCIN_RATE_LIMITED = our own
REM volume trips Target's per-TCIN limiter). Spam is a COST, not a lever. So:
REM WAVE_FIRST_ONLY: after an ATC-level 401/429 no re-POST -- a cold re-entry after
REM 55-70 s (or end the window; the level re-arm opens a fresh one), and
REM SHOT_BANK_GATE waits up to 8 s for a fresh real-click set before that cold
REM shot (a page-signed cold shot still fires -- that is what won 19/20).
REM Checkout-leg re-shoots (cart hold) are untouched. Kill: TARGET_WAVE_FIRST_ONLY=0.
set TARGET_WAVE_FIRST_ONLY=1
REM WAVE_FIRST_EDGE=1 applies the cold re-entry to the 429 lottery as well (the
REM census: 2,233/2,236 ATC 429s = ERR_A2C_TCIN_RATE_LIMITED, share climbing with our
REM own re-POSTs, 0 orders from 5,292 deep tickets). =0 restores the 2-3 s ticket
REM cadence for empty-429s only. With WAVE_FIRST_ONLY=1 the 401-PULSE above is
REM superseded (a 401 now always takes the longer cold re-entry).
REM 2026-09-23 post-run: 1 to 0 (docs/CLAIMS.md C-0923-01, C-0923-02). On the
REM 09-23 restock (5 windows, 4 hot 30th Celebration TCINs) every account fired
REM at t=0, slept 55-70 s, fired once more and the window ended: 37 shots in
REM about 9 in-stock minutes, NOTHING fired 3-55 s into any window, 1 edge pass.
REM The census above pooled every SKU and is confounded (the retry loop breaks
REM on success, so deep shots exist only in windows that kept failing). Re-run
REM on HOT SKUs only at matched window age, from a fresh context, it is NOT
REM ESTABLISHED either way (short vs long own-gap p=0.33-0.40; one night is 83
REM percent of the sample and flips the sign). So this is a BET, not a fix:
REM edge and DCO 429s re-fire at the 2.0-3.0 s edge cadence (about 40 tickets
REM per account per race instead of 2); a 401 still takes the 55-70 s cold
REM re-entry and its bank gate. Refract runs 3.5 s and says keep submitting
REM (reported, not verified here). Pre-registered readout and kill rule:
REM tools/analysis/readout_arm_2026_09_23.py -- revert to 1 if 150 re-shots at
REM window age 2-120 s get ZERO edge passes, or 401s exceed 30 percent of shots.
REM Needs TARGET_STUCK_RESET_LIVE_GUARD=1 below (a race now runs past 60 s).
REM 2026-09-25 post-run: KILLED by its own pre-registered rule (readout T4
REM KILL-A1), back to 1. The 09-25 drop fired 1,212 shots at a 2.7 s median
REM gap: 663 re-shots at window age 2-120 s, ZERO admitted past the edge
REM (docs/CLAIMS.md C-0925-01, verified from a fresh context). All 5 edge
REM admissions of the night were a window's FIRST shot, fired within 0.1 s of
REM the flip; first-shot pass rate unchanged vs 09-23 (5/20 vs 1/10). The extra
REM volume bought nothing. A3 keeps 8 s: at the wave-first cadence it holds
REM about 0.13 blind shots per account per window end.
set TARGET_WAVE_FIRST_EDGE=1
set TARGET_WAVE_REENTRY_MIN_S=55
set TARGET_WAVE_REENTRY_MAX_S=70
set TARGET_SHOT_BANK_GATE=1
set TARGET_SHOT_BANK_WAIT_S=8
REM 2026-09-23 post-run A3 -- never fire into gone stock (docs/CLAIMS.md
REM C-0923-03, VERIFIED). Nothing between one failed shot and the next POST
REM read stock: 8 of the 09-23 night 37 shots went out 0.1-19 s after the
REM monitor had already read the TCIN out of stock. =1: a race thread ends
REM its window when the monitor has had no in-stock read of the TCIN for
REM RETRY_OOS_STOP_S seconds (raw reads, not the 20 s hysteresis flag); the
REM level re-arm then opens a fresh race on the next flip. Fails open on
REM missing or stale monitor data. grep RETRY_OOS. Kill: set it to 0.
set TARGET_RETRY_STOP_WHEN_OOS=1
set TARGET_RETRY_OOS_STOP_S=8
REM 2026-09-23 post-run G1 -- a LIVE racer is never treated as stuck
REM (docs/CLAIMS.md C-0923-05, C-0923-08, C-0923-09). Two 60 s stuck-purchase
REM resets read only the state file -- a SILENT one that runs first on every
REM stock update, and one in process_stock_data -- so a race still running
REM past 60 s went back to ready and the next in-stock cycle could open a
REM SECOND race on the same TCIN that re-claims the same accounts. The silent
REM reset already fired on live races 6 times (08-27, 09-15), harmless only
REM because multi-SKU dispatch was off then. With WAVE_FIRST_EDGE=0 a race
REM runs to its 110 s budget, so it would be routine. =1 guards both resets,
REM refuses a race on a TCIN while a racer of its previous race is alive,
REM keeps a live racer worker past the reservation TTL, never hands an account
REM that is racing one TCIN to another, and with 1 ready account runs one
REM purchase at a time. Two adversarial reviews; each guard point is
REM reproduced and mutation-checked in tests/test_retry_oos_stop.py.
REM Kill: set it to 0.
set TARGET_STUCK_RESET_LIVE_GUARD=1
REM 2026-09-17 evening -- ATC-level DCO BURST (docs/HOT_SKU_FIX_2026_09_16.md #13).
REM A DCO-body 429 on the cart_items POST ("Request throttled due to high
REM demand item") means the EDGE LIMITER ADMITTED THE SHOT and the cart
REM service's demand throttle rejected the add. Wave-first treated it like an
REM edge 429 and slept 55-70 s -- walking away from the only moment the edge
REM is open. Every run log: the next ATC by the same identity on the same
REM TCIN within 5 s of a DCO 429 got past the edge again 15/48 times (3 x
REM 201); after 45-90 s, 0/7. 2026-11-04: those counts are pre-09-17 data. In
REM the flip era 09-30..10-29 the same re-POST got past the edge 1/19 - see
REM docs/CLAIMS.md C-1104-04. On 09-11 primary was admitted at 4 flips, got
REM DCO each time, slept ~60 s and got edge-429 on all 4 re-entries; same at
REM the 09-16 Tin flip. So: after a DCO 429 re-POST every 1.0-1.5 s, up to 2
REM times per race thread (since 09-18 only with a banked Shape set, see
REM below); the first edge-429 or 401 ends
REM the burst through the unchanged wave-first branch. Checkout-level
REM FAST_SELLING (the won-cart loop) is untouched. grep [DCO_BURST].
REM Fresh-context code review (same evening): the burst is SHORT on purpose.
REM The census gradient (tools/analysis/census_density.py, CLAIMS C-0917-06)
REM puts our 2nd-3rd own shot on a TCIN in its best bucket (20 pct edge-pass)
REM and the 6th+ in its worst (2 pct); the harvest bank holds 3 real-click
REM sets; a long burst would push the later cold re-entry into the 0/438
REM bucket. So MAX=2 (both re-POSTs land within ~5 s, both carry banked
REM sets). CART_HOLD_CHECK_INTERVAL 4 to 1 s so the silent-hold read is not
REM skipped between burst re-POSTs (a late-landing add + a re-POST 201 would
REM otherwise be a qty-over cart the guard deletes). Readout:
REM tools/analysis/readout_next_drop.py R2.
REM Kill: TARGET_ATC_DCO_BURST=0 (exact prior behaviour); the interval line
REM can stay (a 0.2 s GET at most once per second, only while re-POSTing).
set TARGET_ATC_DCO_BURST=1
set TARGET_ATC_DCO_BURST_MAX=2
set TARGET_ATC_DCO_BURST_MIN_S=1.0
set TARGET_ATC_DCO_BURST_MAX_S=1.5
REM ---------------------------------------------------------------------
REM D1 MULTI-SKU DISPATCH (2026-09-20, BUILT and TESTED; ARMED -- see the set line below)
REM Measured over all 104 run logs (tools/analysis/limiter_key.py): Target's
REM edge limiter is a SHARED per-TCIN VOLUME bucket, not a per-identity
REM cooldown. Pass rate vs prior shots on that TCIN in 120 s: 9.6 pct at 0
REM prior, 1.1 pct at 3-4, 0.4 pct at 9 or more -- and OTHER identities
REM suppress ours across DIFFERENT IPs. A re-shot under 10 s after our own
REM last shot still passes 4/25, so volume is the constraint, not recency.
REM We raced all 3 accounts at ONE TCIN 36 of 36 times on 09-17 while
REM MULTI_SKU_MISS skipped 13 live hot TCINs on 09-16 -- the worst possible
REM allocation against a shared bucket. Refract's documented model is one
REM task per account per product.
REM WITH THIS ON: a single live TCIN behaves EXACTLY as today (the fleet
REM takes every ready worker). A SECOND live TCIN gets 1 worker instead of
REM being skipped outright. The reservation is taken SYNCHRONOUSLY before
REM any thread spawns -- that is the piece whose absence kept this
REM unshipped (a lagging _active_purchases could hand one worker to two
REM SKUs). A stale sweep releases a crashed racer after RESERVE_TTL_S.
REM Tests: tests/test_multi_sku_dispatch.py, 19 checks, in the offline suite.
REM UNPROVEN LIVE. Readout: grep MULTI_SKU_DISPATCH and MULTI_SKU_MISS.
REM Arm by setting the next line to 1. Kill: set it back to 0.
set TARGET_MULTI_SKU_DISPATCH=1
set TARGET_MULTI_SKU_MAX_CONCURRENT=3
REM  2026-09-21: 1 to 2. The measurement that justified the 1-worker cap --
REM  0.038 admits at 9-16 shots vs 0.545 at 2 shots -- was re-verified from a
REM  fresh adversarial context and came back NOT ESTABLISHED:
REM    - it only reproduces under an UNDISCLOSED hot-only, post-08-25 scope;
REM      run as the code comments imply, it is 0.486 vs 0.178 (2.7x, not 14x)
REM    - the two decisive cells are 11 and 28 windows, with 6 and 1 passes
REM    - the retry loop BREAKS on a successful shot (bulletproof_purchase
REM      _manager.py:2233), so low-shot windows are partly windows that
REM      resolved EARLY. The causal arrow is reversed.
REM    - the 17-plus bucket rebounds to 1.000 admits per window -- the
REM      opposite of what a depleting shared bucket predicts
REM    - no window in the whole corpus ever fired 1 account (33/33 and 32/32
REM      identified high-volume windows were all 3 identities), so the
REM      comparison condition the cap was armed on has ZERO instances
REM  2 keeps the reservation discipline CAP_ALWAYS=1 buys -- a second live
REM  TCIN still gets a worker instead of being starved, which is what
REM  CAP_ALWAYS=0 would reintroduce -- while doubling shots on the first.
REM  Revert: set TARGET_MULTI_SKU_WORKERS_PER_TCIN=1
REM  2026-09-23 post-run: 2 to 3 (docs/CLAIMS.md C-0923-04, VERIFIED). On the
REM  09-23 restock alt-1 was logged in and harvesting through all 5 windows
REM  but fired ZERO shots: the cap took primary and business in all 9 races
REM  and no second TCIN was ever live (0 MULTI_SKU_MISS). 3 puts every
REM  account on a lone live TCIN. Cost: a second TCIN that goes live while
REM  all 3 are racing the first gets MULTI_SKU_MISS and is NOT picked up
REM  when a racer frees up -- nothing re-publishes it while it stays in
REM  stock, only its own next out-then-in flip does (docs/CLAIMS.md
REM  C-0924-01, verified 2026-09-24: 23 such skips in 107 run logs, 0 raced
REM  in the same window). 15 such pairs in 27 nights, 2 in the hot era.
REM  Whether a third account
REM  adds an independent ticket is NOT ESTABLISHED (all 3 share the home IP).
REM  Revert: set TARGET_MULTI_SKU_WORKERS_PER_TCIN=2
set TARGET_MULTI_SKU_WORKERS_PER_TCIN=3
set TARGET_MULTI_SKU_RESERVE_TTL_S=120
REM 2026-09-20 CAP_ALWAYS -- dispatch is a LIE without this. The reservation
REM cap was `per_tcin if another TCIN is already held else the whole fleet`, so
REM on a drop where a dozen TCINs flip within seconds the FIRST one takes all 3
REM accounts and every other TCIN prints [MULTI_SKU_MISS] exactly as before.
REM =1 caps EVERY TCIN at WORKERS_PER_TCIN. Its original justification (0.038
REM vs 0.545 admits per window) was re-verified NOT ESTABLISHED on 09-21; the
REM cap is kept for the reservation discipline, not for that number.
REM Kill (prior behaviour): =0
set TARGET_MULTI_SKU_CAP_ALWAYS=1
REM ---------------------------------------------------------------------
REM 2026-09-18 first live night: 6 of 7 burst re-POSTs went out PAGE-SIGNED
REM (log: bank STALE at shot time, past the replay cap -- the flip shot had
REM eaten the only fresh banked Shape set) and all 6 drew an edge 429; the one
REM re-POST that carried a banked set got back through the edge. So a burst
REM re-POST now fires ONLY with a replayable banked set: 0 s check, then up to
REM BANK_WAIT_S for the in-window harvest (one set per 8-10 s); none in time =
REM no re-POST, wave-first decides. grep "no replayable banked set".
REM Kill: TARGET_ATC_DCO_BURST_REQUIRE_BANK=0 (the 09-17 behaviour).
REM 2026-10-11: =0 - a shot that passed the edge and drew FAST_SELLING re-POSTs within
REM 1.0-1.5 s even when the Shape bank is empty (10-09 04:32:35: the night's only admitted
REM shot got no burst because the HUMAN wall had emptied every bank). Burst evidence:
REM 15/48 past the edge within 5 s of a DCO vs 0/7 at 45-90 s. Kill: =1. (2026-11-04: does not reproduce on ident-tagged data, 3/33 vs 0/8; C-1104-04.)
set TARGET_ATC_DCO_BURST_REQUIRE_BANK=0
REM 2026-10-14 (audit A1 #9): with REQUIRE_BANK=0 a burst still waited up to this long
REM for a banked set before firing page-signed, landing the re-POST ~7.5 s after the
REM DCO; the 15/48 evidence above is for re-POSTs within 5 s. 2 s keeps every burst
REM inside ~3.5 s; a set already banked is still used at the 0 s check. Was 6.
set TARGET_ATC_DCO_BURST_BANK_WAIT_S=2
REM 2026-10-14 FX-1014-BURSTSTUCK: no burst bank wait while the executor reports
REM its harvest stuck (PX park, back-off, buttonless streak): that harvest cannot
REM bank a set, so with REQUIRE_BANK=0 the 6 s wait only moved the re-POST to
REM ~7.5 s after the DCO (the 15/48 evidence is for re-POSTs within 5 s). It now
REM fires at ~1.5 s. grep '[DCO_BURST] harvest stuck'.
REM Kill: TARGET_ATC_DCO_BURST_STUCK_NOWAIT=0.
set TARGET_ATC_DCO_BURST_STUCK_NOWAIT=1
set TARGET_CART_HOLD_CHECK_INTERVAL_S=1.0
REM  15) Real PDP referrer on the fast-lane ATC via fetch's `referrer` INIT
REM      option (the headers-object Referer is a forbidden name and never hit
REM      the wire -- shots actually carried the parked homepage//account URL; a
REM      real add carries the full PDP URL). Rollback: set TARGET_ATC_REFERRER_PDP=0
set TARGET_ATC_REFERRER_PDP=1
REM  16) 2026-09-03 REAL-CLICK SHAPE HARVEST + BANKED REPLAY -- the hot-SKU gap.
REM      Every hot-SKU window since 08-07 died 100%% 401 _ERR_AUTH_DENIED on the
REM      shots that passed the edge limiter. Vendor research (Refract/Stellar/
REM      Hidden AIO/Shikari docs, memory reference_target_winning_bot_architecture_2026):
REM      winners never sign a programmatic request -- a HARVESTER drives the REAL
REM      add-to-cart click on an in-stock product, captures the Shape header set
REM      that genuine interaction minted, banks ~3 per task (TTL 5-15 min) and
REM      replays one per shot. Our byte-audit: the main-tab ATC has carried the
REM      -a0 behavioral chunk 0/53,950 times; we never once fired a real page
REM      click. Now (src/session/shape_harvest.py): a harvest tab per identity
REM      parks on a cheap in-stock PDP (TCINS below), human-trajectory CDP-clicks
REM      the real button, the interceptor banks the page-signed X-headers and
REM      FAILS the request before it leaves Chrome (nothing lands, uuid unspent);
REM      the main-tab fast-lane ATC is paused at the request stage and
REM      Fetch.continueRequest swaps in the freshest banked set (after the in-page
REM      hook, so unlike fetch() header injection -- inert since 07-10 -- it hits
REM      the wire). Boot SELFTEST replays banked sets on the warmup dummy POST:
REM      424 = accepted, 3/3 x 401/403 = replay auto-OFF for the run (shots stay
REM      page-signed = the proven path). Bank empty mid-window = page-signed shot.
REM      grep "[HARVEST/" for CAPTURED / REAL_ATC_SHAPE / SELFTEST verdict / REPLAY
REM      on main. TCINS = staples (Tide Pods 42ct, Tide Free 42ct, Bounty 6 triple)
REM      -- swap for any cheap in-stock ship-eligible item; the loop rotates on a
REM      missing/disabled button and says so. Kill-switch: TARGET_SHAPE_HARVEST=0
REM      (exact prior behaviour); replay-only kill: TARGET_HARVEST_REPLAY=0.
set TARGET_SHAPE_HARVEST=1
set TARGET_HARVEST_TCINS=21516452,50225561,53274278
REM 2026-09-20: 3 -> 6. The bank held a replayable set only 21-26 pct of the
REM time, so 6 of 7 DCO burst re-POSTs on 09-18 went out page-signed and all 6
REM drew an edge 429. A live window spends 3 sets in ~4 s (flip shot + 2 burst
REM re-POSTs) while the harvester mints one per ~10 s, so the bank is a buffer
REM filled in quiet time -- at depth 3 it was exactly one burst deep. Refract
REM runs 3 per RUNNING task, continuously replenished, and warns that stacking
REM far past that raises flag risk, so 6 is a measured shortage fix, not a
REM free lunch. Code clamps 1..10. Readout: [HARVEST] bank=N/6 and 'bank STALE
REM at shot time' should nearly vanish. Rollback: =3
set TARGET_HARVEST_BANK=6
set TARGET_HARVEST_TTL_S=300
set TARGET_HARVEST_INTERVAL_S=40
REM 2026-11-18 FX-1118-QUIET: restrict harvest to a daily ACTIVE window (local HHMM-HHMM, wraps
REM midnight) so it does NOT keep a hot bank 24/7 -- round-the-clock PDP traffic is what burned the
REM home IP PX reputation (6944 wall-retries on 11-18, fresh-guest home 89-100 pct filled vs 33 pct on
REM a different resi IP). Outside the window the harvest loop idles: no nav, no click (a LIVE purchase
REM still harvests, so an unexpected off-window drop is never starved). Empty = always active (prior
REM behaviour). All observed drops are 02:00 to 07:14, so 1800-1000 keeps full drop coverage and
REM quiets only the dead 10:00 to 18:00 midday band (~33 pct baseline cut). Kill: blank the value.
set TARGET_HARVEST_ACTIVE_WINDOW=1800-1000
set TARGET_HARVEST_REPLAY=1
set TARGET_HARVEST_SELFTEST=1
set TARGET_HARVEST_IN_WINDOW=1
REM  2026-09-09: harvest on ALL accounts. The 09-04 "primary fails under sweep
REM  load" premise was the hidden-tab bug (run_20260904_001027: warmup tab opened
REM  00:10:59, first click failure 00:11:05, every click after), fixed today by
REM  the visibility guard. Each account needs its own bank (sets are IP-bound and
REM  single-use). Re-skip an account: set TARGET_HARVEST_SKIP=primary
set TARGET_HARVEST_SKIP=
REM 2026-09-09: the REAL 09-07 harvester root cause (supersedes the 09-08 note).
REM The 09-07 click timeouts (4,613 real; the log carries every line twice) were
REM NOT socket contention -- zendriver gives every tab its own CDP socket. The
REM harvest tab was a BACKGROUND tab: every Target.createTarget in desktop Chrome
REM opens a new FOREGROUND tab, so each warmup-tab re-open after the ~75-min
REM sentinel Chrome restart pushed the harvest tab behind it (first click failure
REM 5-45 s later in 11/11 such lives; every capture came before). A hidden tab
REM paints no frames and Chromium releases queued mouseMoved input only via its
REM 5 s rAF fallback timer, so no click budget or move cap could ever win. Fix:
REM probe visibility and re-activate the harvest tab before each click (never
REM over a PARKED account -- a person may be solving), abort a click when one move
REM stalls (>2500 ms = the 5 s fallback fingerprint), close dropped tabs, log
REM per-move timing. grep "[HARVEST/" for "harvest tab is HIDDEN", "re-activated",
REM "click ABORTED", "max_move_ms=". The open budget below only matters past
REM zendriver's own 10 s wait; every 09-07 open failure sat inside a wedged-Chrome
REM phase. Kill: TARGET_HARVEST_VIS_GUARD=0 / TARGET_HARVEST_MOVE_ABORT_MS=0.
REM Never minimize the account Chrome windows while the harvester runs.
set TARGET_HARVEST_TAB_OPEN_TIMEOUT_S=45
set TARGET_HARVEST_CLICK_TIMEOUT_S=12
set TARGET_HARVEST_VIS_GUARD=1
set TARGET_HARVEST_MOVE_ABORT_MS=2500
REM 2026-09-09 audit fixes (docs/FAILURES.md 2026-09-09 detection+shot entry):
REM  - MAX_REPLAY_AGE pinned next to TTL: sets past it are now DISCARDED so the
REM    bank refills (a full-but-stale bank used to freeze the harvester ~2/3 of
REM    every 300 s cycle); the loop also re-clicks past half the cap.
REM  - PREFER_SHIPPING selects the Shipping fulfillment cell once per PDP nav
REM    (every 09-07 capture was a STORE_PICKUP add).
REM  - ATC_BYTEMATCH sends the page's own ATC URL (%%2C + key=) on the fast lane.
REM 2026-09-20: 100 to 300 s. The 100 s cap was an ASSUMPTION (a set older than
REM the Shape token-rotation window is likely dead), never measured -- we throw
REM those sets away, so we could never see whether they work. What IS measured:
REM primary's edge passes show NO decay with set age inside the cap (0-10 s 4/20,
REM 11-30 s 2/20, 31-60 s 3/23, 61-100 s 2/5), while the bank holds a replayable
REM set only 21-26 pct of the time -- which is why 5 of 7 DCO burst re-POSTs on
REM 09-18 went out page-signed. Two independent vendors publish far longer lives
REM (Refract "10-15 minutes, 10 minutes is our safe maximum"; Stellar ships a
REM 300000 ms ATC-cookie expiry), and our own bank TTL is already 300 s. So the
REM cap now matches the TTL. Readout: [HARVEST] "bank STALE at shot time" should
REM nearly vanish and REPLAY lines should show ages above 100 s; if pass rates
REM fall at those ages, put this back to 100.
set TARGET_HARVEST_MAX_REPLAY_AGE_S=300
REM 2026-11-20 FX-1120-STALE (operator goal "gate 1 and 2 is the issue, fix it"). A second,
REM STALE tier of the bank: sets that leave the fresh tier (TTL, replay cap, capacity) are
REM kept until they are STALE_TIER_S old (from mint), at most STALE_TIER_N per account, and
REM ride a shot ONLY when the fresh tier has nothing. That shot would otherwise go page_signed,
REM which reaches the cart service 1 in 284 on the home line and has 0 carts ever, so the
REM downside is bounded to the same keyless 401 (claims-verifier: no 403 ever, the two 431s
REM and two 503s were fresh sets, sizes not ages). 11-06 was the case: ~470 sets minted
REM 02:00-04:59, PX wall at 04:34, bank empty within 300 s, then 258 admitted shots
REM 05:00-07:59 all page_signed, 0 carts. Whether Shape accepts a set older than 300 s is
REM UNMEASURED on Target (no set older than 299 s was ever replayed; inside the cap there is
REM no decay by age). Refract says 10-15 min with 10 as their safe maximum; another bot
REM says hours. So this is a PRE-REGISTERED EXPERIMENT, armed LONG so the readout covers
REM the whole age curve and an 11-06-shaped night: 4 h, 60 sets (= the last ~40 min of
REM minting). Fresh sets always win; the harvest refill logic reads the fresh tier only; a
REM Chrome relaunch flushes both tiers. READOUT: q.py cred_wall2 gains a banked_stale row
REM (REPLAY line carries tier=stale); q.py cred_stale_age bins it by set age. KEEP if
REM banked_stale reaches the cart service clearly above page_signed (~0.4 pct) at n>=20;
REM KILL (=0) if it matches page_signed or draws any 403 / 431 / 503 / PX escalation.
REM Kill: TARGET_HARVEST_STALE_TIER_S=0 (exact prior bank).
set TARGET_HARVEST_STALE_TIER_S=14400
set TARGET_HARVEST_STALE_TIER_N=60
REM 2026-12-17 FX-1217-REFUND: a banked set whose shot the EDGE limiter refused (429
REM ERR_A2C_TCIN_RATE_LIMITED, no x-ssx-hop on that shot's own response) is kept and sent
REM again only when no never-used set under the replay cap is left; max 3 sends per set.
REM Why: 2,387 of 2,603 banked sets since 09-01 went to limiter refusals. That such a set
REM is unspent is INFERRED. Needs TARGET_ATC_RESPONSE_HEADER_CAPTURE=1. grep "REFUND on
REM main shot" / "tier=refund"; readout q.py cred_refund. Kill: set it to 0.
set TARGET_HARVEST_REFUND_LIMITED=1
set TARGET_HARVEST_PREFER_SHIPPING=1
set TARGET_ATC_BYTEMATCH=1
REM ===========================================================================
REM 2026-09-20 IN-CHAIN pre_checkout RETRY -- the hot-SKU conversion fix.
REM Measured over all 104 run logs: a cart whose IN-CHAIN pre_checkout was
REM FAST_SELLING-rejected is 0 for 8; a cart whose in-chain pre returned 2xx
REM converted 14 of 34. ALL FOUR September hot carts read
REM   atc=201 pre=429 po=0 skip=pre_429
REM i.e. the add-to-cart WORKED and the place-order never fired. The gate is
REM transient, not a wall: on 09-18 the same pre_checkout came back 201 at
REM +7.5 s on one cart and +12.4 s on the other -- but by then the
REM place-order drew RESERVATION_FAILURE, i.e. the units were gone. Every
REM order this bot ever placed finished in 2.3-4.0 s end to end.
REM Until now a rejected pre dropped out of the JS chain into the Python
REM ticket loop, so the first place-order left 9-13 s after the cart. Now
REM the chain retries pre_checkout ITSELF every GAP_MS up to MAX attempts
REM inside BUDGET_MS and fires the place-order in the SAME chain on the
REM first 2xx: 5 draws inside the first second. Only a 429 is retried; a
REM 401/424/400 hands back to the legacy path exactly as before.
REM pre_checkout buys nothing and carries no Shape headers, and the
REM throttle answers it in 5-14 ms, so a retry is cheap.
REM grep: "pre_tries=" on the chain-done line.
REM Kill: TARGET_FASTLANE_PRE_RETRY=0 (JS byte-identical to the golden).
set TARGET_FASTLANE_PRE_RETRY=1
set TARGET_FASTLANE_PRE_RETRY_MAX=5
set TARGET_FASTLANE_PRE_RETRY_GAP_MS=250
set TARGET_FASTLANE_PRE_RETRY_BUDGET_MS=1500
REM ===========================================================================
REM 2026-09-13 (docs/FAILURES.md 2026-09-13, run_20260911 per-shot forensics):
REM  EVERY win in history rode a SMALL first-click Shape set (no -a0 chunk). The
REM  harvest tab clicked the same PDP document for ~15 min between reloads, so the
REM  sensor overflowed its 7,900-char -a into -a0 with ~13 min of synthetic
REM  click/move telemetry; those a0=yes sets went 0/14 on limiter-passing shots
REM  (12x401 on the two BD accounts, 431+503 on home-IP primary) and the night's
REM  ONLY 201 (05:19:54) rode a set captured 2 s after a PDP reload (a0=no). The
REM  -a0 bytes are also what pushed 380 cart_items POSTs over the edge's 431
REM  header cap. FRESH_PAGE reloads the PDP before every harvest click so each
REM  banked set is a first-click set; _LIVE=1 allows those reloads during a live
REM  window (wave re-entries need fresh sets too; =0 restores the no-nav-mid-
REM  purchase rule if [WEDGE-PROBE]/TAB_HEALTH lines cluster around reloads);
REM  MIN_GAP bounds the PDP load rate on the exit; PREFER_NO_A0 makes the shot
REM  take the freshest replayable a0=no set over a fresher bloated one. Every
REM  CAPTURED / REPLAY / 431 line now carries hdr_bytes= (cookie / shape / a0)
REM  so 09-16 tells us the edge cap. grep: "fresh page: reloading", "a0_len=",
REM  "req_bytes=". Kill: TARGET_HARVEST_FRESH_PAGE=0 (exact prior behaviour).
set TARGET_HARVEST_FRESH_PAGE=1
set TARGET_HARVEST_FRESH_PAGE_LIVE=1
set TARGET_HARVEST_FRESH_PAGE_MIN_GAP_S=15
set TARGET_HARVEST_PREFER_NO_A0=1
REM ===========================================================================
REM 2026-09-17 HOT-SKU FIX ARMING (the 09-16 0-for). Why and what, in plain
REM words: docs\HOT_SKU_FIX_2026_09_16.md. Plan with evidence:
REM logs\analysis_2026_09_16\wf2\plan_final.md. Every flag below defaults to the
REM prior behaviour in code, so each line's kill-switch is the value named in
REM its note (or deleting the line).
REM ---------------------------------------------------------------------------
REM AC-1 ambiguous-commit latch: a place-order POST that got NO answer (or a
REM manager execution_timeout) latches that identity off that TCIN for 30 min,
REM so no retry or level re-arm can place a second order on a possibly-placed
REM one. grep [AMBIGUOUS_COMMIT] (expect 0) and CHECK ORDER HISTORY if it shows.
REM Kill: TARGET_AMBIGUOUS_COMMIT_LATCH=0 (the won-cart loop below then refuses
REM to arm and stays inert).
set TARGET_AMBIGUOUS_COMMIT_LATCH=1
set TARGET_AMBIGUOUS_COMMIT_LATCH_S=1800
REM The latch is also kept in state\ambiguous_commit_latch.json, so a crash and
REM wrapper relaunch cannot re-race a possibly-placed order (boot line
REM "restored N latch(es)"). Kill: TARGET_AMBIGUOUS_COMMIT_LATCH_PERSIST=0.
set TARGET_AMBIGUOUS_COMMIT_LATCH_PERSIST=1
REM R3 review: a place-order that got HTTP 408/5xx back is treated like one
REM that got no answer (a gateway 504 can arrive after the order was placed):
REM no retry, no DOM click, the AC-1 latch applies. Won-cart tickets always
REM do this. Kill (first fast-lane shot + legacy place-order only):
REM TARGET_PO_5XX_AMBIGUOUS=0.
set TARGET_PO_5XX_AMBIGUOUS=1
REM INF-2: a race state without started_at is stamped, never force-completed
REM with the Unix epoch as its age. Kill: TARGET_RACE_STATE_STARTED_AT_GUARD=0.
set TARGET_RACE_STATE_STARTED_AT_GUARD=1
REM WC-1 won-cart direct checkout loop: when an ATC 2xx cart hits
REM FAST_SELLING at checkout, fire checkout tickets straight away instead of
REM the ~26 s nav/DOM detour and 45 s holds.
REM
REM 2026-09-17 CADENCE RE-TUNE (R5) -- read docs/HOT_SKU_FIX_2026_09_16.md #11.
REM The old 45 s gap came from the 07-21 note that re-shooting into
REM FAST_SELLING went 0-for-~20. That sample was confounded: a third of
REM 07-21's checkout responses were MISSING_CREDIT_CARD_CVV 400s (Endpoint 8
REM landed 07-28), so those re-shoots could not convert whatever the limiter
REM did. The only two drops with ZERO CVV failures are the only two that
REM converted: 07-31 (9 orders, median checkout gap 5.9 s) and 08-04 (4
REM orders, median 5.3 s); 08-04's 02:07:21 order was placed ~2 s after a
REM FAST_SELLING 429 on the same cart. The two hot-SKU carts we have ever
REM won (09-11, 09-16) fired 2 and 6 checkout POSTs at a ~50 s median and
REM converted neither -- on 09-16 only TWO landed while the TCIN still read
REM in stock. So: probe gaps 3,4,5 then one place-order-only ticket every
REM 5 s (+/- jitter) while RedSky reads in stock, which is the 07-31/08-04
REM shape. OOS_TAIL=1 still stops it one ticket after the TCIN goes out of
REM stock (09-16 wasted four POSTs after the Tin was gone).
REM REVERT to the pre-R5 behaviour: TARGET_WONCART_SCHEDULE_S=5,15 +
REM TARGET_WONCART_STEADY_GAP_S=45 + TARGET_WONCART_MAX_TICKETS=14.
REM
REM STOCK_PROBE/HYST = RedSky freshness; MAX_TICKETS per cart; CALL_MAX caps
REM one loop call (it holds the fleet); YIELD_FLEET ends it early when
REM another armed TCIN is live, but only after that call fired a ticket (a
REM held re-entry always fires one). grep [WON_CART_DIRECT] and [FS_TICKET].
REM Kill: TARGET_WONCART_DIRECT=0 (exact legacy path). Probes off:
REM TARGET_WONCART_SCHEDULE_S=0 -- an empty set X= UNSETS the variable, which
REM restores the 5,15 default.
set TARGET_STOCK_PROBE=1
set TARGET_STOCK_HYST_S=20
set TARGET_WONCART_DIRECT=1
REM 2026-09-25 post-run (docs/CLAIMS.md C-0925-02, verified): the gate above
REM admitted only a FAST_SELLING place-order. The night's one cart (business,
REM 1012644665) got a 429 RESERVATION_FAILURE on its in-chain place-order about
REM 1.3 s after the 201, fell to the legacy nav+DOM path, sat 26.7 s in DOM polls
REM on a page that never rendered a button, and got ONE place-order while the
REM TCIN still read in stock. =1 admits a 429 RESERVATION_FAILURE too, so the
REM cart gets the ticket schedule below (about 20 place-order draws a minute)
REM plus the loop's own out-of-stock stop. A 424 RESERVATION_FAILURE stays out
REM (0 of 16 ever followed by an order). The loop stops on a 2xx and latches
REM AC-1 on anything ambiguous, exactly as for a FAST_SELLING entry. Evidence it
REM converts a hot cart: NOT ESTABLISHED (2 recoveries after a 429 RF, both
REM 08-04). grep WON_CART_DIRECT. Kill: set it to 0.
set TARGET_WONCART_RF_ENTRY=1
REM 2026-09-18 verified read-out (two fresh-context agents, docs CLAIMS C-0918):
REM both won carts got ONE checkout draw in their first 3 s (the chain's own
REM pre_checkout, FAST_SELLING at +0.1-0.3 s) then waited 3.1-3.4 s for ticket 1;
REM about 22 pct of gate-facing requests pass; cart 1011960739's line lived at
REM most 13 s and never got a place-order; cart 1011483413's first real
REM reservation attempt came at +17.5 s (a retryable 429 RESERVATION_FAILURE --
REM on 08-04 such a cart won after re-shoots 2.6-2.9 s apart) and its next three
REM draws over 21 s hit the gate, one after a 7.5 s jitter gap. Across every log
REM none of the 8 carts whose chain pre_checkout was FS-rejected converted; all
REM 14 orders were one chain done in about 3 s. So: draws at +1,+2,+3,+5,+7,+10 s
REM then every 3 s with 1 s jitter (2-4 s). With the eviction read a dead cart now
REM ends the loop, so the total POST count per cart falls (last night: 40).
REM REVERT to R5: SCHEDULE_S=3,4,5 + STEADY_GAP_S=5 and delete the JITTER_S line.
set TARGET_WONCART_SCHEDULE_S=1,1,1,2,2,3
set TARGET_WONCART_STEADY_GAP_S=3
set TARGET_WONCART_JITTER_S=1
set TARGET_WONCART_OOS_TAIL_TICKETS=1
set TARGET_WONCART_MAX_TICKETS=40
set TARGET_WONCART_CALL_MAX_S=120
set TARGET_WONCART_HEADROOM_S=45
REM 2026-10-14 RIDE-TO-OOS: 1 to 0. A yield never freed the account for the other TCIN
REM (held_cart_other_tcin sits it out) and ignored eligibility (10-01 04:12 primary yielded
REM a verified cart to a TCIN it had ALREADY bought). Leading bots stay on the product
REM until it is out of stock. Revert: 1.
set TARGET_WONCART_YIELD_FLEET=0
REM 2026-10-14 RIDE-TO-OOS (operator: "mimic the leading bots"; Refract: "keep submitting
REM the order ... Leave it running"). 10 of the 11 won-cart loops that ended while their
REM TCIN read live ended on OUR caps (C-1014-11). LIVE_CAP_EXEMPT=1: the 40-ticket and
REM 120 s caps do not fire while the stock probe reads live (an OOS / unknown probe keeps
REM them); HARD_MAX_TICKETS=1200 (~1 h at ~3 s) is the safety ceiling; RIDE_TO_OOS=1 keeps
REM quiet mode on for the whole ride and never presumes a VERIFIED held line gone.
REM A warmup dummy POST that ADDS its line makes the next ticket re-check the cart.
REM Never a second order: more place-orders on the same cart (C-1011-12). grep
REM "[WON_CART_DIRECT] end" / "NOT presumed gone (ride-to-OOS)" / dummy_add. Kill:
REM RIDE_TO_OOS=0 + LIVE_CAP_EXEMPT=0 + YIELD_FLEET=1 + TTL 900.
set TARGET_WONCART_LIVE_CAP_EXEMPT=1
set TARGET_WONCART_HARD_MAX_TICKETS=1200
set TARGET_WONCART_RIDE_TO_OOS=1
REM 2026-09-18 live read-out (run_20260917_232400, cart 1011483413): a
REM place-order 424 RESERVATION_FAILURE EMPTIES the cart, but the loop only
REM learned that from a later pre_checkout 2xx that the FAST_SELLING gate
REM never let through, so 30 tickets and two held re-entries fired at an
REM empty cart while the TCIN was back in stock. Now the loop reads the
REM cart (Endpoint 6 GET, ~0.3 s) right after a po 424 and after a keyless
REM pre 400; a read that proves our line gone ends the loop as cart_evicted
REM (no hold) and the race re-ATCs. grep "Target emptied the cart".
REM Kill: TARGET_WONCART_EVICTION_READ=0 (exact prior behaviour).
set TARGET_WONCART_EVICTION_READ=1
REM Second pass on the same log: the cart GET is throttled in hot windows too
REM (the 02:43:40 held re-entry read came back 429 and the loop went in blind,
REM 17 tickets at a cart a 424 had emptied two minutes earlier). PRESUME=1: the
REM eviction read retries once after 0.6 s; unreadable twice after a po 424 or
REM a keyless pre 400 = evicted (every 424 on record, 6 of 6, emptied the cart;
REM the qty guard covers a stacked line), and a held marker idle more than 20 s
REM whose read fails twice is dropped for a normal shot. grep "presuming".
REM Kill: TARGET_WONCART_EVICTION_PRESUME=0 (the read result only).
set TARGET_WONCART_EVICTION_PRESUME=1
REM Quiet mode leaked on cart 1011960739 (verified read-out): a harvest run that
REM was already in flight when the cart was won clicked the fulfillment cell at
REM +3.9 s and did a real Add-to-cart click at +5.3-6.0 s of a cart line that
REM lived at most 13 s (quiet mode was checked only at the entry of a run). Now
REM the run re-checks before each of those two actions and stands down.
REM grep "quiet mode began mid-run". Kill: TARGET_HARVEST_QUIET_RECHECK=0.
set TARGET_HARVEST_QUIET_RECHECK=1
REM WC-3 held-cart re-entry: a cart the loop still holds is re-entered with
REM no new ATC when its TCIN reads live again (up to 15 min, 14 tickets per
REM cart); a one-shot boot cart audit keeps or clears a leftover cart.
REM grep [HELD_CART] and [BOOT_CART_AUDIT]. Kill: TARGET_HELD_CART_REENTRY=0.
set TARGET_HELD_CART_REENTRY=1
REM 2026-10-14 RIDE-TO-OOS: 900 to 3600, the code's max, so a held live cart is not retired
REM and DELETED mid-window - 10-01 windows ran 3,760 / 3,938 s. A terminal place-order drops
REM the marker at once, so the 1800 s ambiguous-commit latch is not undercut - verifiers.
REM Revert: 900.
set TARGET_HELD_CART_TTL_S=3600
REM 2026-10-04 pre-drop, operator: FX-1001-A held-line flip strike, v11,
REM verified 10-03 by fresh verifiers 10 and 11. An add-to-cart 400
REM MAX_PURCHASE (our line is already held) at a fresh flip continues in the
REM same chain to pre_checkout then place-order, only when the cart holds
REM nothing but our TCIN with qty at most Q. A held line in a new stock window
REM is struck through the won-cart ticket loop. The legacy whole-cart checkout
REM runs only on a cart read that shows no line of another item. Needs the qty
REM guard, forced on by TARGET_HELD_CART_REENTRY=1 above. grep the markers
REM [HELD_LINE_STRIKE] and [LEGACY_CART_GUARD]. Kill: TARGET_HELD_LINE_FLIP_STRIKE=0.
set TARGET_HELD_LINE_FLIP_STRIKE=1
REM 2026-10-05 pre-drop, gate-hardening audit (docs/CLAIMS.md C-1005-G07 G09 G11,
REM CURRENT_STATE GATE-HARDENING AUDIT). Each verified by fresh claims-verifiers,
REM offline suite green. FX-1005-BOOTSKIP: when Worker 1 fails the boot login
REM probe (a real no-greeting answer, not an init error or timeout) the relaunch
REM runs without that account, which keeps its slot number. A second failure
REM while a skip is in force clears the list. A real login in relogin_one.py
REM clears it, else it expires after 12 h. grep [BOOT_SKIP].
REM Kill: TARGET_BOOT_SKIP_FAILED_W1=0.
set TARGET_BOOT_SKIP_FAILED_W1=1
REM FX-1005-PO2XX: a place-order 2xx other than 200 or 201 is treated as maybe
REM placed (terminal, AC-1 tag) and is never fired again on that cart.
REM Kill: TARGET_PO_2XX_AMBIGUOUS=0.
set TARGET_PO_2XX_AMBIGUOUS=1
REM FX-1005-FOREIGN-KEEP: a won line with another item in the cart goes to the
REM won-cart loop, which deletes only the other line and re-reads the cart
REM before every place-order-only ticket, instead of a whole-cart clear.
REM Inert unless TARGET_PO_2XX_AMBIGUOUS=1. Kill: TARGET_FOREIGN_KEEP_WON=0.
set TARGET_FOREIGN_KEEP_WON=1
REM INS-ATC-NET, log-only: one [ATC_NET] line per main-tab add-to-cart request
REM (wire send time, connection id and reuse, edge ip, ttfb). Kill: TARGET_ATC_NET_META=0.
set TARGET_ATC_NET_META=1
REM 2026-10-06 pre-run audit for a MANY-SKU restock (docs/CLAIMS.md C-1006-01..07,
REM CURRENT_STATE MASS-RESTOCK AUDIT). tests/test_mass_restock_1006.py, offline
REM suite green, fresh claims-verifiers on the code. With WORKERS_PER_TCIN=3 the
REM FIRST TCIN in the RedSky response took all 3 accounts, and every other TCIN
REM live in the same window printed MULTI_SKU_MISS and got 0 shots for as long
REM as it stayed in stock (21 of 51 multi-TCIN windows in the logs, 0 raced late).
REM FX-1006-FAIR: a TCIN dispatched while other not-yet-raced TCINs read in stock
REM on a window opened under 20 s ago takes ceil(firing free over 1 plus others)
REM accounts, so same-sweep flips get one first shot each, and never reserves an
REM account that would sit it out. A lone flip, or one beside old windows only,
REM still takes all 3. grep MULTI_SKU_FAIR_SHARE. Kill: TARGET_MULTI_SKU_FAIR_SHARE=0.
set TARGET_MULTI_SKU_FAIR_SHARE=1
REM FX-1006-MISS: a MULTI_SKU_MISS TCIN keeps a re-arm hint, so the 3 s level
REM re-arm re-offers it until an account frees, least-recently-dispatched first.
REM Never a TCIN one of our accounts bought in its current stock window.
REM grep MULTI_SKU_MISS_REARM. Kill: TARGET_MULTI_SKU_MISS_REARM=0.
set TARGET_MULTI_SKU_MISS_REARM=1
REM FX-1006-KEEP: a failed TCIN absent from another TCIN's stock event is no
REM longer reset to a bare ready row the re-arm never re-offers, while the
REM monitor reads it in stock. Kill: TARGET_STOCK_RESET_KEEP_LIVE_FAILED=0.
set TARGET_STOCK_RESET_KEEP_LIVE_FAILED=1
REM FX-1014-REBUY (2026-10-14 23:0x, operator: "more units is fine", 10-01): a TCIN one
REM of our accounts BOUGHT keeps being offered to the OTHER accounts while it reads in
REM stock (10-01: two accounts sat on WON carts 62 min on primary's bought TCIN, no
REM ticket). The buyer -- and any account with a possibly-committed order (AC-1) --
REM sits it out ("bought_this_window") until the TCIN reads out of stock after the
REM purchase and a new window opens. Buyers persist in state\rebuy_buyers.json.
REM Three opus verifier rounds (C-1014-23); round 3: no refutation, residual NOT
REM ESTABLISHED = a committed order answered as a non-ambiguous non-2xx. Needs
REM MISS_REARM=1 above. grep "[REBUY]". After a drop with a purchase: order history.
REM Kill: set TARGET_REBUY_NONBUYERS=0
set TARGET_REBUY_NONBUYERS=1
REM FX-1006-YIELD: a racer in the 55-70 s wave-first wait after an edge 429 or
REM a 401 ends its window early, keeping that result, when a skipped TCIN reads
REM in stock on a window under 20 s old and this account would not sit it out,
REM so the next re-arm tick gives that account a first shot there. Inert unless
REM MISS_REARM=1. grep WAVE_YIELD. Kill: TARGET_WAVE_FIRST_YIELD_MISSED=0.
set TARGET_WAVE_FIRST_YIELD_MISSED=1
REM FX-1006-LOCK: the stock handler takes the purchase-state snapshot before
REM the dashboard lock, so it can no longer deadlock against a finishing racer
REM that takes the two locks the other way round. Kill: TARGET_SHARED_LOCK_ORDER_FIX=0.
set TARGET_SHARED_LOCK_ORDER_FIX=1
REM 2026-10-11 FX-1011-CADENCE (docs/CLAIMS.md C-1011-01..10, CURRENT_STATE 2026-10-11).
REM On 10-09 the items sat buyable 8-32 min and each account fired 2 shots per race,
REM 55-70 s apart (1.7/min); 686/690 POSTs drew the edge 429. The limiter's state is per
REM TCIN and exists before our first contact (first-ever POSTs to 8 new TCINs 24/24
REM limited while the same Chromes' decoys passed), so every shot is a draw. Every account
REM now re-shoots 3.0-4.5 s after an edge / ATC-level DCO 429 inside the unchanged 110 s
REM race budget (~22 shots per race); 401s, bank gate, RETRY_OOS, the live-racer guard and
REM the FX-1006 yield are unchanged. grep FAST_CADENCE / RETRY_CADENCE. Operator 10-11:
REM "this should be fixed, no need for a flag" = on for every account. Readout R-FAST.
REM Kill: TARGET_FAST_CADENCE_IDENTS=0 (or =alt-1 for a one-account A/B).
REM 2026-10-22 REVERTED to 0 (post-run wf_442ea88e-7cc retire candidate, C-1021-06; E2 guest test C-1022-01):
REM on its only armed night (10-16) 0/19 races passed wall 1 vs 4/136 before (p=1.0, no benefit) and it drained
REM the bank (869/1,151 re-shots page-signed). E2 (verifier PARTIALLY CONFIRMED): Shape admits about the first 6
REM protected POSTs on a product from this machine, then answers keyless 401 for 20-50 min, at ANY cadence; fast
REM re-shots spend that budget within seconds of the first pass-through (10-01: 6 admits then 70/70 401), slow
REM re-shots spread it over minutes. Alternating-night arm. Readout R-CAD-1022: q.py first_shot_era (home volleys
REM past wall 1, vs 10-16 0/7) + keyless-401 share of past-limiter shots (q.py walls) + grep FAST_CADENCE = 0.
REM Re-arm: TARGET_FAST_CADENCE_IDENTS=all.
REM 2026-10-23 RE-ARM as an alt-1-only A/B (R-FAST-1023): the full-history analysis (C-1023-26) shows the
REM limiter admit is a site-wide lottery with probability p; fast cadence is free upside only when p is
REM nonzero, which 10-16 (its one armed night, 0 benefit) was not. alt-1 fast (3-4.5 s re-entry), while
REM primary and business stay slow (55-70 s) in the same races as a control. Money-safe (verifier CONFIRMED:
REM cadence only, no checkout, qty or cap effect). Readout: q.py walls plus admits split by ident.
REM NO-DATA when the next window is closed. Kill or revert: set it to 0. Fleet A/B: set it to all.
REM 2026-11-05 KILL (operator 'take full control'; wf_01563dbe-d1b P4). 0 = wave-first for
REM all accounts. The alt-1 fast-cadence A/B is retired: the 11-04 throughput verification
REM found re-shooting ATC does not buy carts and may cost them (10-29 alt-1 fast 158 shots =
REM 1 cart vs primary slow 16 shots = 2 carts), and fast re-shots DRAIN the Shape bank to
REM page-signed (10-16: 869/1151), the authentic-sensor path we are trying to protect.
REM Reversible: one-account A/B =alt-1; fleet =all. See memory project_detection_vs_demand.
set TARGET_FAST_CADENCE_IDENTS=0
REM 2026-10-06 run diagnostics, all log-only (no behaviour change). The stall
REM watchdog dumps every thread's Python stack into the run log when a core lock
REM stays held 45 s or the stock sweep stops 90 s, and prints [HEALTH] (memory,
REM threads, handles, Chrome count, disk) every 5 min. Kill: TARGET_STALL_WATCHDOG=0.
set TARGET_STALL_WATCHDOG=1
REM F1 TARGET_THREAD_START_GUARD (2026-10-19, guard v2 verified): monitoring_loop starts
REM purchase_thread before stock_thread, each start() in its own try/except
REM ([MONITORING_LOOP] [ERROR] ... start failed + traceback); a start that never became alive
REM is retried on the SAME object (at most 3), replacements are capped at 3. Kill: set it to 0.
set TARGET_THREAD_START_GUARD=1
REM 2026-10-08 23:5x pre-drop (live fix): four boots in a row exited 87 on the
REM homepage 'Hi,' greeting probe timing out at 10 s while every jar was a MEMBER
REM and the relogin pass said already logged in. Give the greeting 30 s, and when
REM it is still not found decide by the /account URL, the same signal the relogin
REM pass trusts (a logged-out session still redirects to login and exits 87).
REM grep LOGIN_CHECK. Kill: TARGET_LOGIN_PROBE_ACCOUNT_FALLBACK=0, TIMEOUT back to 10.
set TARGET_LOGIN_CHECK_TIMEOUT_S=30
REM 23:58 DISARMED: readiness then showed primary + business GUEST (sut=G); the /account
REM URL check is the relogin pass's own guest blind spot (09-28), so the fallback would
REM boot guest sessions. Hand login + the 'Hi,' probe decide. Code stays, default off.
set TARGET_LOGIN_PROBE_ACCOUNT_FALLBACK=0
REM FX-1014-JARGUARD (2026-10-14 post-run): never write a GUEST jar (idToken sut=G) over a
REM MEMBER jar (sut=R). On 10-14 the wrapper relogin pass (/account URL test) and the in-bot
REM sentinel saved guest cookies over target*.json without reading sut (C-1014-02/04).
REM Prints [JAR_GUARD] lines; relogin_one marks guests "GUEST (sut=G)". Kill: =0.
set TARGET_JAR_GUEST_GUARD=1
REM FX-1014-GUESTSEEN (2026-10-14): the sentinel's ladder passes on the account page's
REM "Account"/"Orders" text, which a guest page also shows -- on 10-14 07:03 two GUEST
REM accounts logged logged_in=True all morning. With =1 the sentinel then reads the live
REM accessToken: no member id = "[SENTINEL] Wn/acct: logged_in=False (GUEST)", which
REM boot_check reports as a member:acct WARN. Observational only. Kill: =0.
set TARGET_SENTINEL_MEMBER_CHECK=1
REM FX-1014-SENTSTAGGER (2026-10-14): each sentinel check holds that account's page lock
REM ~2 s; all three accounts were checked within 3 ms, so a flip landing in that instant
REM waited on EVERY account. Account i is now checked i x 30 s after the first, so a
REM normal check holds one account at a time (opus verifier K3). Kill: set it to 0.
set TARGET_SENTINEL_STAGGER_S=30
REM 2026-11-04 FX-1104-SENTINEL-DEFER (orchestration mandate; C-1104-09). The sentinel's 300-s /account
REM navigation holds the account page lock and collided with the window open in 3 of 5 windows on
REM 10-30 (first-shot delays 2,182 / 7,996 / 621 / 1,927 ms vs 28-47 ms unaffected); hot orders only
REM ever come from a cart won inside the first ~2 s (0/574 later place-orders got 200, C-1104-03).
REM =1: skip the navigation (and the page lock) while any TCIN is live, a window started under 180 s ago,
REM or local time is 01:30-04:30 -- ONLY when the member token is known healthy (TTL at least 900 s); an
REM unknown / guest / expired token always runs the check. Byte-identical when =0. Verified by two
REM claims-verifier passes (V8 + re-verify, all parts CONFIRMED), offline gate 80/80.
REM Readout (pre-registered): python tools/events/q.py first_shot_delay --run ID + the [SENTINEL]
REM greps in its header. PASS = every ident at most 150 ms in at least 90 percent of windows, no ERR_UNAUTHORIZED / guest
REM increase vs run_20261029_231605. Kill: TARGET_SENTINEL_DEFER=0. Knobs (defaults):
REM TARGET_SENTINEL_DEFER_RECENT_S=180, TARGET_SENTINEL_QUIET_LOCAL=01:30-04:30,
REM TARGET_SENTINEL_DEFER_MIN_TOKEN_S=900.
set TARGET_SENTINEL_DEFER=1
REM FX-1014-KICK (TARGET_REARM_KICK) is built but NOT ARMED: two opus rounds refuted it
REM (yields come in bursts -- all 3 accounts within ~0.1 s on 10-09 -- and a kick hands
REM the fresh flip to the first exiter alone; kicked publishes also starve full ticks).
REM [STOCK][OTHER] once a minute: the monitor's other bucket by HTTP status and
REM error type and by exit. Kill: RESILIENT_OTHER_LOG=0.
set RESILIENT_OTHER_LOG=1
REM /16 steering away from souring subnets at INFO, once a minute per set.
REM Kill: RESILIENT_SUBNET_STEER_LOG=0.
set RESILIENT_SUBNET_STEER_LOG=1
REM WC-2 hygiene on a held cart: no forced /cart re-warm before a legacy
REM re-shoot, no warmup /cart nav while a cart is held, no fleet cycle-warm
REM while stock is live, no duplicate pre_checkout, and a ride that ends as
REM won_cart_ride_timeout instead of a false purchase_impl_hang browser
REM restart. Kill: TARGET_RESHOOT_FORCE_REWARM=1, the other four =0.
set TARGET_RESHOOT_FORCE_REWARM=0
set TARGET_HOLD_QUIET_WARMUP=1
set TARGET_WARMUP_CYCLE_SKIP_ON_STOCK=1
set TARGET_FASTLANE_SKIP_DUP_PRE=1
set TARGET_WON_CART_RIDE_CLEAN_EXIT=1
REM FL-1: on a 12 s fast-lane evaluate timeout, one 2 s read aborts the page
REM chain unless the place-order already started, so a stuck ATC or
REM pre_checkout is retried instead of being treated as a possible
REM double-buy. Armed because the node abort tests pass (stage S5).
REM Kill: TARGET_FASTLANE_STAGE_TRACK=0.
set TARGET_FASTLANE_STAGE_TRACK=1
REM DX-1 log-only diagnostics for the next audit: [EXPOSURE] per shot,
REM [IDENT_CENSUS] per race, atc_t0= atc_rt= arrival stamps, envoy_ms=,
REM [FS_TICKET], cart_qty=, RedSky pickup fields ([STOCK WATCH] pickup= and
REM [STOCK PICKUP]). Kill: each =0.
set TARGET_EXPOSURE_LOG=1
set TARGET_FASTLANE_T_STAMPS=1
set TARGET_FS_TICKET_LOG=1
set TARGET_IDENT_CENSUS=1
set TARGET_FASTLANE_LOG_CART_QTY=1
set TARGET_REDSKY_STORE_OPTIONS_LOG=1
REM HV-1 harvest: a SKIPped account also turns replay off; a buttonless
REM harvest load is probed once per nav (MISS-PROBE, at most 10 screenshots a
REM run) and a PerimeterX page parks that harvester 300 s (no nav, no click);
REM the bank gate stops waiting while the harvest is stuck; a relaunch
REM flushes the bank. Live re-nav on a miss stays OFF until probe data exists.
REM grep MISS-PROBE, [PX-CHALLENGE/harvest], [BANK_GATE] skipped.
REM Kill: each flag =0, except the PX park. Turn the PX park off with
REM TARGET_HARVEST_MISS_PROBE=0 (that also stops the probe). PX_PARK_S is
REM clamped to 30..3600 s, so PX_PARK_S=0 still parks 30 s.
REM MISS_SHOTS_MAX=0 means no screenshots.
set TARGET_HARVEST_SKIP_DISABLES_REPLAY=1
set TARGET_HARVEST_MISS_PROBE=1
set TARGET_HARVEST_MISS_SHOTS_MAX=10
set TARGET_HARVEST_PX_PARK_S=300
set TARGET_HARVEST_MISS_RENAV_LIVE=0
set TARGET_BANK_GATE_ADAPTIVE=1
set TARGET_HARVEST_FLUSH_ON_RELAUNCH=1
REM 2026-10-14 FX-1014-PXRENAV: while the probe keeps reading a HUMAN challenge
REM the parked harvest tab was never re-navigated (10-09: three accounts re-probed
REM one challenged document 139x over ~4 h; no banked set for the rest of the drop).
REM A challenge can clear in place (10-05), so the first park stays; a SECOND
REM verdict on the same document loads the next decoy instead. Parks double per
REM challenged document (PX_PARK_S .. PX_PARK_MAX_S=3600); at most
REM PX_RENAV_MAX_PER_H=3 such loads an hour; never while a purchase is live or a
REM won-cart loop runs. grep 'loading the next decoy', 'PX re-nav'.
REM Kill: TARGET_HARVEST_PX_RENAV=0.
REM RETIRED 2026-11-06 (post-run wf_1656c678-6c2): 0 captures recovered during the PX park
REM across 3 walled nights (10-22, 10-23, 11-06: 66 re-navs in 05h-08h, 0 captures). The re-nav
REM churns the already-walled profile for no measured benefit. Re-arm only if a walled night shows
REM RENAV capturing any creds during a park. Evidence: logs/analysis_2026_11_06/.
set TARGET_HARVEST_PX_RENAV=0
REM 2026-11-14 FX-1114-PXRECONFIRM: =1 re-reads the DOM after ~2.5s before parking on a
REM container-only PX verdict: a persistent strong marker parks, a placeholder that clears does
REM not (ported from the lane harvester). Kill: =0 (exact prior).
REM CORRECTION 2026-11-19 (claims-verifier, 11-06 MISS-PROBE screenshots): the 11-14 premise that
REM the 11-06 parks were a "Product not found" placeholder flash is WRONG -- they were a REAL
REM Quick verification / Press and hold wall (same PX reference id on 10 identical shots; the
REM title was the PDP shell under the block page). 11-06 drained the bank because nothing could
REM mint behind a real wall for ~5 h, which FX-1119-RESERVE below addresses. A real wall whose
REM container reads un-filled would not park under this flag -- unobserved so far, open risk.
set TARGET_HARVEST_PX_RECONFIRM=1
REM 2026-11-18 FX-1118-PXFILLED: the REAL home-IP / drop-band Press and Hold renders in a CROSS-ORIGIN
REM overlay, so press_hold/denied/px_iframe all read False and ONLY px_container_filled fires. With this
REM flag OFF the PX_RECONFIRM block discards the container marker as "not strong" and the harvest does NOT
REM park -- it kept rotating INTO the wall ~6944x on 11-18 (run_20261118_002152), hammering the home IP's
REM PX reputation ~385 PDP loads/hr, 24/7. MEASURED self-inflicted: fresh-guest home PDPs then walled
REM 89-100 pct (filled) vs 33 pct on a different resi IP (same decoys/time) = our IP ~2.7x over baseline.
REM =1 promotes a FILLED container to a 300s park (doubling to PX_PARK_MAX 3600s) so the harvest STOPS
REM hammering a wall it cannot clear, letting the IP recover. Requires PX_RECONFIRM=1 (on, above).
REM claims-verifier CONFIRMED-with-caveats 2026-11-18 (contingent on PX_RECONFIRM=1, which is on; the
REM filled verdict is measured to fire on the real wall -- 6944x on the bot tab 11-18, + home/resi probes).
REM Kill: =0 (exact prior behaviour -- back to hammering the wall).
set TARGET_PX_FILLED_STRONG=1
REM 2026-11-19 FX-1119-RESERVE: bank survival under a PX wall. On 11-06 the edge limiter OPENED and
REM admitted 273 shots -- every one page-signed (0 carts) because the harvest had been walled for
REM ~5 h and the bank was empty (page-signed shots reach the cart 0 of 282 lifetime past the edge;
REM banked sets 13 of 116). The wall is applied when a PDP DOCUMENT is loaded (11-18 probes: PDP fully
REM rendered, challenge as a filled overlay); the Shape sensor is minted client-side and the harvest
REM interceptor fails the add before it leaves Chrome; on every walled night the already-loaded
REM warmup tab in the SAME Chrome kept getting 424 on its dummy cart POST for hours. So: a second
REM RESERVE PDP document per identity, loaded only in CLEAN time (primary captured within CLEAN_S,
REM not parked, no purchase live; re-loaded every REFRESH_S) and NEVER re-navigated otherwise, mints
REM banked sets while the primary is PX-parked, backed off, or buttonless twice in a row. It marks
REM itself dead (no nav) on a PX overlay, a missing button, or two clicks without a cart_items POST;
REM sets over MAX_HDR_BYTES are not banked (09-11 bloated -a0 sets drew the edge 431 header cap).
REM Cost: one extra PDP load per identity per REFRESH_S in clean time; zero during a wall.
REM grep "RESERVE " under [HARVEST/: "document ready", "wall-mode", "click to capture", "dead:",
REM "oversized", and CAPTURED lines ending in src=reserve; window census gains "reserve opens=".
REM Kill: TARGET_HARVEST_RESERVE=0 (exact prior behaviour: no second tab, no extra load, no line).
set TARGET_HARVEST_RESERVE=1
set TARGET_HARVEST_RESERVE_REFRESH_S=1800
set TARGET_HARVEST_RESERVE_CLEAN_S=600
set TARGET_HARVEST_RESERVE_RETRY_S=600
set TARGET_HARVEST_RESERVE_MAX_HDR_BYTES=15500
REM INF-1: print the sentinel ticks skipped while a purchase is in flight.
REM Kill: TARGET_SENTINEL_LOG_SKIPS=0.
set TARGET_SENTINEL_LOG_SKIPS=1
REM ---------------------------------------------------------------------------
REM U1 = (c), chosen 2026-09-17: PARK alt-1 on the hot TCINs. On 09-16 alt-1
REM (BD 168.158.x) drew 61/181 carts-401s and 0/120 limiter passes there, and
REM its shots add our own volume to the per-TCIN limiter that primary (the
REM only hot-SKU converter) must pass. alt-1 keeps racing every other SKU.
REM 2026-09-17 evening (log re-read, docs/HOT_SKU_FIX_2026_09_16.md #12):
REM business is parked on the same TCINs. Its hot-SKU record in September is
REM 0/331 limiter passes (0/182 on 09-16, 0/16 on 09-11) and every one of its
REM flip shots lost to primary's, which arrives first from the home IP. Its
REM shots only added volume: on 09-16 primary's shots on the Tin saw a median
REM of 9 of OUR OWN shots on that TCIN in the previous 120 s (3 accounts x 2
REM shots per ~65 s race) and passed 4/180; on 09-11 (sparse, re-arm dead)
REM primary passed 7/20. The 09-09 census: 5 or more own shots in 120 s went
REM 0/438 vs 10 pct cold. With both parked, primary alone fires 2 shots per
REM ~65 s race on a hot TCIN (own prior count 1-2 = cold). business keeps
REM racing every regular SKU, where BD still converts.
REM Boot line [PARK]; per race: sits out ... account_parked_hot.
REM Format acct:tcin,tcin;acct2:tcin -- keep the quotes, never use pipes. Add
REM each new hot TCIN you arm here (to BOTH entries). Kill: delete the line
REM (nobody parked); to put business back on the hot TCINs only, delete the
REM ';business:...' half.
REM 2026-09-20 UNPARKED. The park existed because alt-1/business fired from
REM Bright Data exits and their shots only added volume to the per-TCIN bucket
REM primary had to pass. Both are now on the HOME line (config/target_accounts
REM .json proxy_url="") and MULTI_SKU_CAP_ALWAYS gives each TCIN exactly one
REM worker, so they now work OTHER live hot TCINs instead of sitting idle.
REM Restore the park: git checkout this file, or re-add the set line below.
REM set "TARGET_PARK_ACCOUNT_TCINS=alt-1:1010892078,1010892076,1010892069,1010892067,1010892068,1010892065,1012422107,1011407490,1010892075,1010892071,1012055696,1011960739,1011209279;business:1010892078,1010892076,1010892069,1010892067,1010892068,1010892065,1012422107,1011407490,1010892075,1010892071,1012055696,1011960739,1011209279"
REM BG-1: halve the background (idle harvest + warmup) volume the two added
REM accounts put on primary's home exit. Measured: home line goes 0.08 to 0.17
REM scored req/s, still 5.9x under the 1/s ban floor. Kill: delete both lines.
set TARGET_BG_SLOW_ACCOUNTS=alt-1,business
set TARGET_BG_SLOW_FACTOR=2
REM business relaunches at 1800 s instead of 2100 s. On its own that only
REM gives the two BD Chromes different cycles (7 and 8 sentinel ticks), which
REM still land on the same tick about every 4.7 h. DESYNC_S therefore defers
REM business by one tick whenever alt-1 is due on the same tick or relaunched
REM in the last 120 s, so the two never relaunch together.
REM grep "relaunch deferred one sentinel tick".
REM Kill: delete the OFFSETS line; TARGET_CHROME_RELAUNCH_DESYNC_S=0.
REM 2026-09-20: inert now -- TARGET_CHROME_MAX_AGE_S only relaunches PROXIED
REM Chromes and all three accounts are on the home line. The 09-10 soak showed
REM the wedge hit ONLY the two proxied Chromes (home-IP primary ran 18 h clean),
REM so moving them home should retire the wedge itself. Restore with the proxies.
REM set TARGET_CHROME_MAX_AGE_OFFSETS=business:-300
set TARGET_CHROME_RELAUNCH_DESYNC_S=120
REM Identity-rest enforcement (ID-1) stays off under (c).
set TARGET_IDENTITY_REST=0
REM ---------------------------------------------------------------------------
REM 2026-10-14 NOTE: this U1 block is history. All three accounts have been on the HOME
REM IP since 09-20 and BG-1 is armed above; only HS-1 (TARGET_HOME_SHARE_GUARD) stays off.
REM (FX-1014-EGRESS may move alt-1 to a hotspot: its loopback proxy_url then makes it a
REM "proxied" Chrome for TARGET_CHROME_MAX_AGE_S.)
REM U1 = (a), alt-1 on the HOME IP: NOT ARMED. Its in-drop guard HS-1
REM (TARGET_HOME_SHARE_GUARD: 2 primary carts-401s on one TCIN in 30 min park
REM alt-1 on every TCIN for 1 h) and volume cap BG-1 (TARGET_BG_SLOW_ACCOUNTS,
REM TARGET_BG_SLOW_FACTOR) were built 2026-09-17 (review round R1) and are
REM offline-tested only. Only once you have confirmed alt-1 and primary use a
REM different address, card and phone:
REM  1. stop the bot;
REM  2. in config\target_accounts.json set alt-1 proxy_url to an empty string
REM     and timezone to America/Chicago (commit the config first);
REM  3. run hand_login_all.bat AFTER the edit (the tz change is a new device
REM     seed), then check_session_readiness.py (3/3 MEMBER) and
REM     preflight_fp_drop.py (its shared-IP WARN is expected);
REM  4. in this file delete the TARGET_PARK_ACCOUNT_TCINS and
REM     TARGET_CHROME_MAX_AGE_OFFSETS lines (DESYNC_S may stay) and add
REM       set TARGET_HOME_SHARE_GUARD=1
REM       set TARGET_BG_SLOW_ACCOUNTS=alt-1
REM       set TARGET_BG_SLOW_FACTOR=2
REM  5. launch once. Revert: restore proxy_url and timezone, hand-login again.
REM U1 = (b), keep alt-1 on BD and run the rest experiment: ID-1 enforcement
REM was built 2026-09-17 (review round R1), NOT armed. To run it, delete the
REM park line and change the TARGET_IDENTITY_REST line above to 1 (defaults:
REM rest 150 s after 2 of the last 3 shots are carts-401s, BD accounts only,
REM never primary, never two accounts at once on one TCIN). grep [IDENT_REST].
REM ---------------------------------------------------------------------------
REM U2 per-TCIN qty pin -- ARMED 2026-09-18 after the first live read-out
REM (run_20260917_232400): primary won two carts; on 1011483413 the checkout
REM FAST_SELLING gate opened twice inside 40 s and BOTH real reservation
REM attempts failed at qty 2 (RESERVATION_FAILURE, then the 424 emptied the
REM cart). At the instant that gate opens inventory is at its scarcest; one
REM unit can be reserved whenever two can, not the reverse.
REM 2026-09-20 review finding 10 -- read this before adding TCINs: the SKU
REM that produced that evidence, 1011483413 (Pitch Black BB), is deliberately
REM NOT pinned and NOT parked. It belongs to the 1011483xxx family that
REM produced EVERY order this bot has ever placed, all at qty 2 (07-24, 07-31
REM x9, 08-04 x4). Pinning it would halve the units on the only family that
REM converts, on evidence of n=2 with no proof the quantity mattered. The pin
REM covers only the 13 hot 30th-Celebration TCINs, where we have never
REM converted at ANY quantity, so a pin of 1 costs nothing there.
REM SUPERSEDED 2026-09-22 (operator decision): every product_config.json
REM entry now carries qty 2, so this pin makes EVERY TCIN qty 2, hot ones
REM included; the qty-1 rationale above is history. A pin of 1 would hold
REM only while TARGET_PDP_QTY_LOOKUP stays off (the default). grep QTY.
REM Kill: TARGET_QTY_PER_TCIN=0 (the "qty" keys are then ignored).
set TARGET_QTY_PER_TCIN=1
REM ===========================================================================
REM  INDEPENDENT LANE FIRING (2026-10-24, pen-test / limiter stress-test).
REM  src/lanes/ gives each account its own autonomous ATC firing lane. Each lane
REM  has its own proxy IP, its own Shape harvest bank, and its own cadence policy.
REM  From the edge limiter and Shape, N lanes = N independent shoppers.
REM
REM  The core change: wave-first's 55-70s fleet-wide sleep is replaced by per-lane
REM  fast retry (3-4.5s) on each lane's OWN IP bucket. A 401 on lane A says nothing
REM  about lane B's Shape budget. The edge limiter is still per-TCIN and site-wide,
REM  but Shape is per-session -- so N independent sessions = N independent Shape chances.
REM
REM  TARGET_LANE_MODE=1 enables the lane pool alongside (not replacing) the existing
REM  purchase manager. The pool reads config/target_accounts.json and builds one lane
REM  per (account x IP) combination.  TARGET_LANE_IPS selects which proxies the lanes
REM  use; each unique IP gets a Shape harvester Chrome and each account x IP gets a
REM  curl_cffi shooter.  201 carts hand off to the account's existing Chrome for checkout.
REM
REM  Cadence knobs (per-lane, independent of the fleet wave-first settings):
REM    LANE_FAST_MIN/MAX_S  = retry delay after an edge 429 (each lane's own bucket)
REM    LANE_COOL_401_S      = cool-off after COOL_401_STREAK consecutive Shape 401s
REM    LANE_RACE_BUDGET_S   = max time one lane spends on one TCIN (default 110s)
REM
REM  Diagnostics: grep [LANE_EXEC] and [LANE_POOL]. Each lane prints its own shot log
REM  with per-shot status, response time, and race age. pool.print_status() gives a
REM  per-lane summary table (shots, edge_pass_rate, shape_pass_rate, orders).
REM
REM  Kill: TARGET_LANE_MODE=0 (exact prior fleet behaviour unchanged).
set TARGET_LANE_MODE=0
set TARGET_LANE_FAST_MIN_S=3.0
set TARGET_LANE_FAST_MAX_S=4.5
set TARGET_LANE_COOL_401_S=25.0
set TARGET_LANE_COOL_401_STREAK=3
set TARGET_LANE_RACE_BUDGET_S=110
REM  Lane v2 (2026-10-25): Shape-harvester + curl_cffi shooter architecture.
REM  Each unique exit IP gets a guest Chrome harvester that continuously produces
REM  Shape tokens. Shooters (one per account x IP) fire ATC via curl_cffi using
REM  those tokens.  201 carts hand off to the account's existing Chrome for checkout.
REM  TARGET_LANE_IPS: comma-separated list of proxy specs to use for lanes.
REM    reserve:0,reserve:1      = BD reserve pool indices
REM    resi:0,resi:1,...        = IPRoyal residential pool indices
REM    sweep:8,sweep:9          = BD sweep pool indices (careful: shared with monitor)
REM    all_reserve / all_resi   = entire pool
REM    Full URLs also accepted.
REM  Empty = all reserve + all residential (default).
REM  2026-10-26: SWITCHED to residential-only harvesters (all_resi) per the Refract
REM  split -- residential for SHOOTING, ISP for MONITORING. The stock monitor already
REM  runs on the BD ISP sweep pool (config/proxyIps.json "proxies"); it is untouched by
REM  this key. NOTE: still inert while TARGET_LANE_MODE=0, and NOT yet drop-validated --
REM  the 10-23 drop refused 119/119 shots on BOTH home and resi (C-1023-10), so the
REM  resi>home limiter edge is UNPROVEN; measure it at a live drop before MODE=1.
set TARGET_LANE_IPS=all_resi
REM  Harvester knobs:
set TARGET_LANE_HARVEST_INTERVAL_S=4.0
set TARGET_LANE_TOKEN_TTL_S=300
REM  Shape freshness (C-1027, inert while MODE=0; armed for when lanes go live):
REM  NEWEST_FIRST=1 draws the freshest token (matches the proven pop_fresh); with
REM  active harvesting the drawn token is seconds old. MAX_USE_AGE_S=90 refuses to
REM  FIRE a token older than the proven path's own 90s Shape-staleness bound, so a
REM  STALLED harvester reports no-token instead of replaying wire-stale Shape.
set TARGET_LANE_BANK_NEWEST_FIRST=1
set TARGET_LANE_TOKEN_MAX_USE_AGE_S=90
REM  CHROME_MAX_AGE_S: proactive relaunch age. Residential is clamped in code to
REM  720s regardless (C-1023-12: IPRoyal CDP freeze onset 17-21 min; stay under it).
set TARGET_LANE_CHROME_MAX_AGE_S=780
REM  STALL_FAILS: consecutive failed harvests that trigger a reactive relaunch (a
REM  frozen Chrome before max-age); reactive relaunches are rate-capped at 6/hour.
set TARGET_LANE_STALL_FAILS=3
REM  PX_PROBE=1 (default): read-only PX/HUMAN wall check on the harvester PDP; on a
REM  wall, relaunch a fresh guest profile (C-1023-14: the wall is profile-bound).
set TARGET_LANE_PX_PROBE=1
set TARGET_LANE_COOKIE_REFRESH_S=60
REM  Warmup: harvesters must produce N tokens before the first race.
set TARGET_LANE_WARMUP_TOKENS=5
set TARGET_LANE_WARMUP_TIMEOUT_S=120
REM ===========================================================================
REM  7) Non-destructive relogin: the 20:24 sentinel escalation signed primary
REM     OUT before the Shape-burned login failed, leaving a GUEST token for the
REM     next drop. Now the jar is snapshotted pre-signout and restored when the
REM     login fails. Kill: TARGET_RELOGIN_RESTORE_ON_FAIL=0
set TARGET_RELOGIN_RESTORE_ON_FAIL=1

REM ---------------------------------------------------------------------------
REM  Token keep-fresh ON (2026-07-12, CORRECTED). The F5 research overturned the
REM  earlier "harvesting causes a Shape block" theory: our inline fetch() re-signs
REM  Shape per request, so we PASS Shape (424, never a 403 block) ? the ATC 401 is
REM  the WRITE-AUTH/member-token layer, not Shape. Token freshness is THE #1 lever.
REM  Keep-fresh keeps a MEMBER token hot 24/7 (the sentinel's rung-0 member-token
REM  check every ~5 min), so the bot is drop-ready no matter WHEN it is started
REM  (fixes the "started hours before the drop -> 4h token expired -> 401" gap).
REM  It is member-aware: if it can only mint a GUEST token (degraded login-session)
REM  it escalates the ladder to a credential relogin. The 07-10 guest-churn was a
REM  concurrent live session (personal Chrome logged into an account) evicting the
REM  token faster than the relogin cap ? OPERATIONAL fix: sign out / close any
REM  personal-browser Target tabs before the drop. Kill-switch: set to 0.
REM 2026-09-28 pre-drop: KEEP-FRESH OFF. Since 2026-09-25 about 06:00 nothing in
REM the bot can mint a member token (rung 1 token_refresh 404 on 253 of 253 tries,
REM rung 2 /account reload 0 of 12 on live sessions, 09-28 run). A member token
REM lives 4 h and only a hand login or the wrapper-start relogin_one.py pass mints
REM one. With =1 the keep-fresh repair DELETED each live token about 3.5 h after
REM its mint (09-28 19:44, primary and alt-1, 27 min left) and each false 401x3
REM heartbeat verdict deleted one too (3 on 09-28). =0: no in-bot path deletes the
REM token, so it lives its full 4 h; the sentinel falls back to the pre-07-07
REM /account navigation check. docs/CLAIMS.md C-0928-02, C-0928-03, C-0928-04.
REM Kill: set it back to 1 once minting works again.
set TARGET_TOKEN_KEEPFRESH=0
REM 2026-09-28 pre-drop: NO IN-BOT SCRIPTED RE-LOGIN. 0 of 6 on 09-28 (username
REM did NOT advance), and each attempt cleared the live browser cookies and left the
REM account a GUEST (idToken sut=G stamped at each attempt). =0 blocks the only
REM caller (session_manager _credential_relogin_allowed), so a live login-session
REM outlives its token and the next wrapper start can re-mint from it. The
REM wrapper-start relogin_one.py pass is not affected. C-0928-02, C-0928-04.
REM Kill: delete this line.
set TARGET_RELOGIN_MAX_PER_6H=0
REM 2026-09-25 post-run (docs/CLAIMS.md C-0925-04): the member-token mint went
REM from 80 of 80 to 0 of 62 at 06:01 on all three accounts and Target's answer
REM was never logged. =1 logs rung 1's HTTP status and, on a failed rung 2,
REM where the /account load landed (a login redirect = dead login-session;
REM /account with no token = the mint itself). LOG ONLY. grep mint rung.
REM Kill: set it to 0.
set TARGET_TOKEN_MINT_LOG=1
REM FX-1018-STARTVALIDATE (2026-10-19, C-1018-17, verifier PARTIALLY CONFIRMED -> armable): the
REM start pass's /account validation retries ONLY when the page load RAISES (CDP / websocket
REM error), 2 extra tries 2 s apart, never on a login redirect or a guest page, so a transient
REM exception no longer signs a MEMBER profile out into typed logins. The reason log lines
REM ([ACCOUNT] validation error / validation: not logged in) are always on. Needs
REM TARGET_RELOGIN_MAX_PER_6H=0 kept. Kill: set it to 0.
set TARGET_START_VALIDATE_RETRIES=2
REM TARGET_SIGINT_ATTRIB (2026-10-19 build C-1018-37, ARMED 2026-10-20 after an Opus pre-arming
REM verifier): on a console Ctrl+C / SIGTERM / KeyboardInterrupt, app.py and relogin_one.py print ONE
REM [SYSTEM] [SIGINT_ATTRIB] line (idle_ms, foreground window, bot_ctl stamp age) so a kill can be told
REM apart: bot_ctl stop vs UNATTRIBUTED (a person or macro at the console). Log only; exit paths,
REM deadman and the second-Ctrl+C hard exit are unchanged. Kill: set it to 0.
set TARGET_SIGINT_ATTRIB=1

if not exist "%PYTHON%" (
    echo [ERROR] venv python not found ? checked .venv\Scripts and venv\Scripts
    echo Create the venv first, then re-run. Closing in ~30s.
    REM Bounded wait via ping (not pause/timeout): pause hangs forever on an
    REM unattended boot, and timeout returns instantly without a real console.
    ping -n 31 127.0.0.1 >nul
    exit /b 1
)

REM ---------------------------------------------------------------------------
REM  Personal-Chrome Target sign-out (2026-07-13). The operator's own Target
REM  login IS the bot's `primary` account, so a normal browsing session signed
REM  into target.com is a SECOND live session on that account ? Target rotates
REM  the member token out from under the bot's session (the 07-10 guest-churn:
REM  every account holding a GUEST token at fire time). Confirmed 07-13: the
REM  personal Chrome held 48 target.com cookies incl. a live refreshToken.
REM  "Remember to sign out before the drop" failed three sessions running, so
REM  the bot heals it: close Chrome, delete ONLY target.com cookies, reopen
REM  Chrome with the tabs restored. Runs BEFORE the account logins so the bot's
REM  sessions end up the only live ones. Kill-switch: set CHROME_SIGNOUT_SKIP=1.
REM  Never fatal ? a stale personal session degrades a drop, it can't break the bot.
REM ---------------------------------------------------------------------------
REM ---------------------------------------------------------------------------
REM  2026-09-08 SINGLE-INSTANCE guard. Two app.py bots at once is the 09-04
REM  disaster: ~6 req/s from two instances poisoned the Bright Data pool's
REM  HUMAN/PerimeterX standing for days. check_single_instance.py is read-only
REM  (kills nothing) and exits 9 if another app.py is already running.
REM  Kill-switch: set SINGLE_INSTANCE_GUARD_SKIP=1
REM ---------------------------------------------------------------------------
REM reset errorlevel so a skipped guard can't inherit a stale 9 (2026-09-09)
ver >nul
if not "%SINGLE_INSTANCE_GUARD_SKIP%"=="1" "%PYTHON%" check_single_instance.py
if !ERRORLEVEL! EQU 9 (
    echo [!date! !time!] single-instance guard TRIPPED: app.py already running - not launching >> "%RUNLOG%"
    echo.
    echo   Another app.py bot is ALREADY running on this machine.
    echo   Running two at once poisons the proxy pool - see the 09-04 incident.
    echo   Close the other bot first, then re-run this script. Closing in ~30s.
    ping -n 31 127.0.0.1 >nul
    exit /b 9
)

echo === signing personal Chrome out of Target  --  !date! !time! ===
"%PYTHON%" chrome_target_signout.py
echo [!date! !time!] chrome target sign-out done code=!ERRORLEVEL! >> "%RUNLOG%"

REM ENSURE_ARMED_PROFILE_SIGNALS (2026-10-19, C-1018-20/22, guestprof v2 verified): the exit-87
REM branch below (and the scheduled ensure-armed tasks, via the USER environment set with setx)
REM treat a fresh relogin 'GUEST (sut=G)' label or a boot-probe failure as 'this PROFILE needs its
REM ONE scripted forced login' (at most 1 per account per 6 h, fail-closed stamp, voided by a newer
REM success). Both the task and this wrapper must see the same value. Kill: set it to 0 here
REM AND reg delete HKCU\Environment /v ENSURE_ARMED_PROFILE_SIGNALS /f.
REM 2026-12-10 (FX-1210-ALLMEMBER D7): MOVED up here from inside :loop. The pre-loop member gate below
REM (all_members.py classify -> ensure_armed.profile_signals_on) runs BEFORE :loop, so while the line sat
REM after app.py the first gate call saw only the inherited USER environment. Same value, still ONE line.
set ENSURE_ARMED_PROFILE_SIGNALS=1

REM ---------------------------------------------------------------------------
REM  FX-1210-ALLMEMBER (2026-12-10, operator: "whenever the bot starts, all 3 accounts should be
REM  usable, not just 1 or 2" / "everything automated"). Built + ARMED 2026-12-10.
REM  WHY: the pre-loop `relogin_one.py all` below is validate-first: it loads /account, and a GUEST
REM  session passes that test ("already logged in", 7 of 19 passes since 11-01 were flagged GUEST),
REM  its exit code is only logged, and app.py launched regardless -> a start with 1 or 2 usable
REM  accounts, and exit 87 loops (11-24, 11-28, 11-29). state\ensure_armed.disable also made the
REM  exit-87 repair (ensure_armed --mode exit87) a no-op on a hand-started wrapper.
REM  WHAT (tools\ops\all_members.py, reuses ensure_armed.jar_state / LOGIN_ENV, no token rules copied):
REM  before app.py, and in the exit-87 branch, every enabled account that is NOT a member (guest jar,
REM  expired login-session, live boot-skip entry) gets the SCRIPTED forced login in the hand-login env,
REM  at most TARGET_ALLMEMBER_MAX_ATTEMPTS per start and TARGET_ALLMEMBER_CAP_PER_6H per account per
REM  6 h (ensure_armed's last_forced_login stamp counts), RELOGIN_MAX_ATTEMPTS=1 per call, a jar
REM  snapshot restored if an attempt leaves it unreadable. A code prompt (needs_code) or a PX wall
REM  (px_wall) is detected, logged once and never retried. The old `relogin_one.py all` then runs
REM  refresh-only (RELOGIN_NO_TYPED_LOGIN=1): living sessions re-harvest, nobody gets a second,
REM  default-env typed login. Summary line: grep "[ALLMEMBER] members=" in logs\relogin.log and here.
REM  MODES (TARGET_START_ALL_MEMBERS): warn = repair, then launch with whatever is a member, never
REM  block (ARMED: the 23:15 auto-arm must not end a night with zero accounts running because one
REM  needs a code). require = repair, then DO NOT launch until every enabled account is a member,
REM  re-classifying the jars every TARGET_ALLMEMBER_REQUIRE_WAIT_S (no typed login), for at most
REM  TARGET_ALLMEMBER_REQUIRE_MAX_WAITS checks, then launches anyway. Operator's option only: edit the
REM  line below to =require. A hand login (relogin_one.py ACCT --manual --force) releases it.
REM  KILL: TARGET_START_ALL_MEMBERS=0 (this wrapper runs the same commands in the same order as the
REM  pre-12-10 pass: relogin_one.py all / ensure_armed --mode exit87; the extra gate variables below and the
REM  moved ENSURE_ARMED_PROFILE_SIGNALS line stay set but nothing reads them, and RELOGIN_NO_TYPED_LOGIN is
REM  cleared). NOT byte for byte.
REM  TARGET_ALLMEMBER_CLEAR_SKIP=1: a boot-skip entry is dropped when its account is VERIFIED a member
REM  by a successful login here (the jar alone never clears it: it stays member-shaped on a guest
REM  profile). TARGET_ALLMEMBER_BOOT_LINE=1: app.py prints [ALLMEMBER_BOOT] (boot_check row all_members).
REM  TARGET_LOGIN_CLASSIFY is passed to relogin_one by all_members.py itself.
REM ---------------------------------------------------------------------------
set TARGET_START_ALL_MEMBERS=warn
set TARGET_ALLMEMBER_MAX_ATTEMPTS=2
set TARGET_ALLMEMBER_CAP_PER_6H=2
REM  TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=4 (2026-12-13): a relogin_one call that logs "typed attempts=0 username_typed=0" (nothing
REM  typed at all: the login page never offered the username field) does not use the 2-per-6h typed cap; it is bounded on its own
REM  at this many page-opens per account per 6 h (state\ensure_armed.json all_member_untyped). An attempt that typed the email
REM  but never reached the password step counts as a typed attempt. A malformed all_member_untyped record = cap reached (fail
REM  closed). 0 = untyped accounting OFF: every attempt counts against the typed cap exactly as before 12-13 (it is NOT a gate
REM  kill; TARGET_START_ALL_MEMBERS=0 is).
set TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=4
REM  FX-1213-SIGNOUT (2026-12-13): RELOGIN_SIGNOUT_HARD=1 makes relogin_one.py full_signout escalate once when /account still
REM  has a session after the first clear (storage.clear_data_for_origin x4 + network/storage cookie clears, re-verify), logs
REM  href + sut in the verify line, and probes the page ("signout-incomplete") before the username search. WHY: relogin.log,
REM  after "verify -> SIGNED OUT" the username field was NOT found in 0 of 173 cycles; after "STILL HAS SESSION" in 17 of 21
REM  resolved cycles (13/14 landing on /, 4/7 on /account); 12-13 13:20 and 13:23 primary failed twice that way, nothing typed.
REM  The gate's forced logins (all_members.py sets it in their env) and the wrapper's own relogin passes (these set lines) get it.
REM  ensure_armed's scheduled forced logins (23:15 / 01:30 / exit-87) do NOT: it is deliberately not in ensure_armed.LOGIN_ENV
REM  (scheduled-task runs have it OFF) until the hard clear has been seen to work live. Kill: 0.
set RELOGIN_SIGNOUT_HARD=1
REM  FX-1214-PASSKEY (2026-12-14): RELOGIN_PASSKEY_SUPPRESS=1 keeps the Windows Security "Choose a passkey" dialog off the
REM  typed logins. WHY: primary has a passkey flow; ~2 s after its username is submitted Target calls navigator.credentials.get()
REM  and Windows raises the dialog (CredentialUIBroker.exe) until the script's fallback click moves on (~10 s). relogin_one.py gives
REM  the login tab a CDP virtual platform authenticator that never signals presence: the request stays pending inside Chrome, the
REM  page reads the same passkey capabilities (true/true), no OS dialog. MEASURED 12-14: primary forced login flag off = 1 dialog,
REM  flag on = 0 dialogs, both LOGGED IN with the same step timing (username advanced via native after ~11 s); business and alt-1
REM  on = 0 dialogs, LOGGED IN (the ~11 s on primary's username step is the same either way: the dialog is cosmetic, it
REM  does not cause it). SCOPE: every relogin_one.py browser this wrapper starts (refresh-only passes too, where no passkey
REM  request is made), the gate's forced logins (all_members.py defaults it to 1 by itself) and an ensure_armed --mode exit87
REM  started from here (inherits this env). NOT the SCHEDULED ensure_armed forced logins (23:15 / 01:30: not in
REM  ensure_armed.LOGIN_ENV), NOT hand_login*.bat, NOT the in-bot credential relogin (session_manager, off while
REM  TARGET_RELOGIN_MAX_PER_6H=0). Log: grep "PASSKEY" logs\relogin.log. KILL: the literal value 0 (deleting this line
REM  leaves the gate's logins ON through their own default).
set RELOGIN_PASSKEY_SUPPRESS=1
REM  FX-1214-ENTRY (2026-12-14): RELOGIN_SIGNIN_RECOVER=1 cures "username field NOT found". CAUSE (MEASURED in lab runs on a
REM  cookie-less profile, nothing typed): Target's sign-in page only renders when the browser holds a login-session cookie, which
REM  gsp.target.com auth_codes sets when you arrive through /account or the homepage "Sign in or create account" button. relogin_one
REM  opens the sign-in URL directly; without that cookie the page loads and then sends the browser to the homepage with the sign-in
REM  flyout open. It only ever worked because full_signout's verify had already gone through /account and auth_codes to /login:
REM  relogin.log, 0 of 159 scripted logins missed the field after a SIGNED OUT verify, 21 of 27 after STILL HAS SESSION. With the
REM  flag on, a missing username field starts an UNTYPED, time-bounded ladder (about 100 s worst case): /account, else the flyout
REM  button, then the normal sign-in URL is reopened so the page is the usual variant (keep-me-signed-in present). A PX challenge
REM  on the page ends the ladder at once. SCOPE: every login() call that inherits this env: this wrapper's relogin passes, the
REM  gate (all_members.py defaults it to 1 by itself), an exit-87 ensure_armed, and the in-bot credential relogin (dormant while
REM  TARGET_RELOGIN_MAX_PER_6H=0). NOT the scheduled ensure_armed logins, NOT hand_login*.bat. Log: grep "recover" in
REM  logs\relogin.log. KILL: the literal value 0.
set RELOGIN_SIGNIN_RECOVER=1
set TARGET_ALLMEMBER_RETRY_DELAY_S=120
REM  TARGET_ALLMEMBER_BUDGET_S=720 (2026-12-10 verifier follow-up): gate time per wrapper START, shared by its
REM  phases (start or exit87, then dead; the dead phase spends only what the gate has left, state\all_member_budget.json,
REM  refresh-pass time not counted). Unbudgeted worst case was 3 accounts x 2 attempts x 600 s + delays, about an
REM  hour. Past the budget no NEW login starts, the unrepaired accounts are logged, rc 20, and the launch goes
REM  ahead in warn mode. TRUE worst case from the gate's first line to app.py: 720 s budget + up to 60 s overrun
REM  (the last login's timeout is max(60, remaining)) + 10 s process-tree kill + the refresh-only
REM  `relogin_one.py all` pass (<= 600 s) + ~15 s state-lock waits = about 1405 s, 23-24 min (NOT 720 s), on top of
REM  the ~1 min sign-out / readiness steps. ensure_armed's wait for the new run log follows it (<= 30 min).
REM  The "up to 60 s overrun" is NOT the whole overrun: the verifier MEASURED a worst start + dead gate time of
REM  793 s with budget 720 = the 60 s timeout floor + 10 s kill + 8 s stagger, plus state-lock waits. And if
REM  state\all_member_budget.json cannot be saved, the dead phase finds no record and gets a FULL budget again.
REM  KILL: 0 = unbounded. Any gate rc other than 0 or 20 makes the wrapper fall back to the pre-gate pass.
set TARGET_ALLMEMBER_BUDGET_S=720
REM  TARGET_ALLMEMBER_PX_HOLD_S=1800: a PX wall (px_wall, rc 5) is recorded per account (state\ensure_armed.json
REM  all_member_px_wall) and honoured 6 h in every phase like needs_code; ALSO, while ANY px_wall record is younger
REM  than this many seconds (same home IP: a forced login into a walled IP deepens the wall), no account gets a
REM  typed login, in this pass or in a later phase: those accounts end login_failed with the reason logged. 0 = no hold.
REM  ensure_armed's scheduled forced logins (23:15 / 01:30 and its exit-87 mode) honour the SAME hold and the 6 h
REM  walled-account rule (ensure_armed.px_hold_s owns the default); a record the state file would not take is kept in
REM  state\all_member_hold.json, which every check reads too.
REM  DISABLE NOTE: state\ensure_armed.disable does NOT stop this gate's forced logins (it only governs ensure_armed's
REM  own scheduled runs). TARGET_START_ALL_MEMBERS=0 is the switch for the gate.
set TARGET_ALLMEMBER_PX_HOLD_S=1800
set TARGET_ALLMEMBER_CLEAR_SKIP=1
set TARGET_ALLMEMBER_BOOT_LINE=1
set TARGET_ALLMEMBER_REQUIRE_WAIT_S=300
set TARGET_ALLMEMBER_REQUIRE_MAX_WAITS=36

REM ---------------------------------------------------------------------------
REM  Multi-account session refresh ? run ONCE, before the restart loop.
REM
REM  Brings every enabled account in config\target_accounts.json to a
REM  logged-in state and harvests its cookies (target.json / target-2.json /
REM  ...), which the WorkerPool then consumes (it auto-sizes from the same
REM  file). --auto does a SILENT REFRESH first (living sessions just re-harvest,
REM  no login, no Shape exposure) and only credential-logs the dead ones.
REM
REM  Deliberately OUTSIDE the :loop. app.py crash-restarts relaunch app.py
REM  only ? re-running logins on every relaunch would be a login storm that
REM  trips Shape new-device challenges. Refresh once at wrapper start; the
REM  account session lasts days, far longer than one overnight run.
REM
REM  Skipped automatically when target_accounts.json is absent (single-account
REM  legacy setups keep using relogin.py / their existing target.json).
REM ---------------------------------------------------------------------------
if exist "%~dp0config\target_accounts.json" (
    echo === ensuring all account sessions are logged in  --  !date! !time! ===
    echo [!date! !time!] account login: relogin_one.py all >> "%RUNLOG%"
    REM relogin_one.py all = the PROVEN flow: per account, validate-first; only
    REM dead accounts get a full sign-out + re-login (username-first with the
    REM config email+password, KMSI, requestSubmit, 3x retry); each session saved
    REM to target.json / target-2.json / ... which the WorkerPool then consumes.
    REM NOTE: uses !delayed! expansion ? the old %ERRORLEVEL% here expanded at
    REM PARSE time of this whole block (always 0), so failed logins were logged
    REM as code=0 and went unnoticed.
    set "ALLMEMBER_ON="
    set "ALLMEMBER_RC=0"
    set "AM_FALLBACK="
    if "!TARGET_START_ALL_MEMBERS!"=="warn" set "ALLMEMBER_ON=1"
    if "!TARGET_START_ALL_MEMBERS!"=="require" set "ALLMEMBER_ON=1"
    if defined ALLMEMBER_ON (
        echo [!date! !time!] ALLMEMBER gate: all_members.py --phase start >> "%RUNLOG%"
        "%PYTHON%" tools\ops\all_members.py --phase start --runlog "%RUNLOG%"
        set "ALLMEMBER_RC=!ERRORLEVEL!"
        echo [!date! !time!] ALLMEMBER gate done code=!ALLMEMBER_RC! ^(0 = all members, 20 = not all^) >> "%RUNLOG%"
        if not "!ALLMEMBER_RC!"=="0" if not "!ALLMEMBER_RC!"=="20" set "AM_FALLBACK=1"
        if defined AM_FALLBACK echo [!date! !time!] ALLMEMBER gate FAILED with code !ALLMEMBER_RC! -- falling back to the pre-gate pass for this start >> "%RUNLOG%"
        if defined AM_FALLBACK set "ALLMEMBER_RC=0"
        if not defined AM_FALLBACK set "RELOGIN_NO_TYPED_LOGIN=1"
    )
    "%PYTHON%" relogin_one.py all
    echo [!date! !time!] account login done code=!ERRORLEVEL! >> "%RUNLOG%"
    set "RELOGIN_NO_TYPED_LOGIN="
    REM the refresh-only pass records accounts whose LIVE /account check failed; give them the same capped login
    if defined ALLMEMBER_ON if not defined AM_FALLBACK (
        echo [!date! !time!] ALLMEMBER gate: all_members.py --phase dead >> "%RUNLOG%"
        "%PYTHON%" tools\ops\all_members.py --phase dead --runlog "%RUNLOG%"
        set "AM_RC=!ERRORLEVEL!"
        echo [!date! !time!] ALLMEMBER dead phase done code=!AM_RC! >> "%RUNLOG%"
        if "!AM_RC!"=="0" set "ALLMEMBER_RC=0"
        if "!AM_RC!"=="20" set "ALLMEMBER_RC=20"
    )
) else (
    echo [INFO] config\target_accounts.json not found ? single-account legacy mode ^(relogin.py^).
)

REM ---------------------------------------------------------------------------
REM  Drop-readiness echo (2026-07-14). After the sign-out + account logins above,
REM  print a per-account MEMBER-session verdict so a cold/guest account is VISIBLE
REM  at startup instead of discovered mid-drop. Reads the freshly-harvested
REM  target*.json jars ? zero browser, ~2s, read-only. INFORMATIONAL ONLY: never
REM  blocks the launch (app.py + TARGET_TOKEN_KEEPFRESH keep healing 24/7). This
REM  is the whole pre-drop check baked in, so no separate command is needed.
REM  Kill-switch: set DROP_READINESS_SKIP=1.
REM ---------------------------------------------------------------------------
if not "%DROP_READINESS_SKIP%"=="1" (
    echo === drop-readiness check  --  !date! !time! ===
    "%PYTHON%" check_session_readiness.py
    echo [!date! !time!] drop-readiness check done code=!ERRORLEVEL! >> "%RUNLOG%"
)

REM FX-1210-ALLMEMBER require mode (not armed): hold the launch until every enabled account is a member.
REM Re-classifies the jars only, never a typed login; bounded, then launches anyway.
set /a AM_WAITS=0
:allmember_wait
if not "!TARGET_START_ALL_MEMBERS!"=="require" goto :allmember_done
if "!ALLMEMBER_RC!"=="0" goto :allmember_done
if !AM_WAITS! GEQ !TARGET_ALLMEMBER_REQUIRE_MAX_WAITS! (
    echo [!date! !time!] ALLMEMBER require: gave up waiting after !AM_WAITS! checks -- launching anyway >> "%RUNLOG%"
    echo ALLMEMBER require: waited long enough, launching with the accounts that ARE members.
    goto :allmember_done
)
ping -n !TARGET_ALLMEMBER_REQUIRE_WAIT_S! 127.0.0.1 >nul
"%PYTHON%" tools\ops\all_members.py --phase recheck --runlog "%RUNLOG%"
set "ALLMEMBER_RC=!ERRORLEVEL!"
set /a AM_WAITS+=1
goto :allmember_wait
:allmember_done

set /a ATTEMPT=0
set /a RELOGIN_BURSTS=0

:loop
set /a ATTEMPT+=1
echo.
echo === launch #%ATTEMPT%  --  %date% %time% ===
echo [%date% %time%] launch #%ATTEMPT% app.py >> "%RUNLOG%"

"%PYTHON%" app.py
set "EXITCODE=%ERRORLEVEL%"

echo [%date% %time%] app.py exited code=%EXITCODE% >> "%RUNLOG%"
echo.

REM ---------------------------------------------------------------------------
REM  Clean exit = operator stop, NOT a crash (2026-09-15 fix). app.py only ever
REM  reaches exit code 0 through its SIGINT/SIGTERM/SIGBREAK handler (os._exit(0))
REM  -- someone pressed Ctrl+C to stop for the morning, or the OS is logging off.
REM  A real crash never exits 0 (uncaught -> 1, access violation -> 0xC0000005,
REM  not-logged-in -> 87, deadman -> 2). Auto-relaunching after a clean stop was
REM  the 2026-09-11 footgun: the Ctrl+C reached app.py (exit 0) but not this batch,
REM  the loop relaunched, launch #2 died 0xC0000005 on the not-yet-released Chrome
REM  --user-data-dir lock, and launch #3 ran on as an unsupervised orphan. So a
REM  clean exit ENDS the wrapper; the crash-restart loop below still catches every
REM  genuine crash. Kill-switch (pre-09-15 always-relaunch): set WRAPPER_RELAUNCH_ON_CLEAN_EXIT=1
if "%EXITCODE%"=="0" if not "%WRAPPER_RELAUNCH_ON_CLEAN_EXIT%"=="1" (
    echo [%date% %time%] clean exit ^(operator stop^) -- wrapper done, not relaunching >> "%RUNLOG%"
    echo.
    echo app.py shut down cleanly ^(operator stop^). Wrapper done -- not relaunching.
    echo To run again, re-run this script.
    ping -n 6 127.0.0.1 >nul
    goto :done
)


REM ---------------------------------------------------------------------------
REM  Exit code 87 = app.py booted but the Target session was NOT logged in
REM  (2026-07-03 fix: it used to idle forever as a dashboard-only zombie).
REM  Recover the PROVEN way: re-run relogin_one.py all (home IP, validate-first)
REM  and relaunch. Burst guard: after 3 consecutive 87-cycles, cool down 10
REM  minutes so a genuinely-broken account can't login-storm Shape all night.
REM  2026-10-14 C-1014-10: relogin_one.py all cannot see a GUEST jar - C-1014-02 - so
REM  10-14 looped 54 times on guest accounts. First give each GUEST / signed-out jar ONE
REM  scripted forced login - the env that went 2/2 on 10-14 - at most once per account
REM  per 6 h; member jars are never touched. grep [LOGIN] in logs\ensure_armed.log.
REM  2026-10-19 C-1018-20: this branch reads the jar FILE only. A GUEST PROFILE whose jar file
REM  still reads member (TARGET_JAR_GUEST_GUARD keeps it so) is invisible to it, and the
REM  validate-first relogin says 'already logged in' (C-1014-02), so the 87-loop cannot heal
REM  itself (10-19 01:30: 3 launches in 4 min). ENSURE_ARMED_PROFILE_SIGNALS=1 (built 10-19,
REM  ARMED 2026-10-19 09:44 after the guestprof-v2 verifier, C-1018-24) adds the relogin GUEST
REM  label + the boot-probe failure as signals.
REM  Kill: edit the set line below to ENSURE_ARMED_EXIT87=0 (it overwrites any environment
REM  value on every pass, so setting the variable outside this file does nothing).
REM ---------------------------------------------------------------------------
set ENSURE_ARMED_EXIT87=1
REM ENSURE_ARMED_ROWLOG (2026-10-19 build C-1018-31, ARMED 2026-10-20 after an Opus pre-arming
REM verifier): when ensure_armed maps a boot_check to a non-GREEN verdict it logs ONE [BOOTROWS]
REM line naming the failing rows (log only, never changes the verdict). The scheduled tasks read
REM the USER environment (setx), this line keeps the wrapper's exit-87 branch in agreement.
REM Kill: set it to 0 here AND reg delete HKCU\Environment /v ENSURE_ARMED_ROWLOG /f.
set ENSURE_ARMED_ROWLOG=1
REM ENSURE_ARMED_STATUS_FAILCLOSED (2026-10-19 build C-1018-31 / M-1019-01, ARMED 2026-10-20 after
REM an Opus pre-arming verifier): a FAILED bot_ctl status read (timeout, non-JSON, exception) used
REM to count as 'not running' and could force-login over a LIVE bot; with 1 ensure_armed logs
REM [STATUS] ... failed and touches nothing that run. Cost: a flaky read while the bot is down
REM leaves it down until the next task. The scheduled tasks read the USER environment (setx).
REM Kill: set it to 0 here AND reg delete HKCU\Environment /v ENSURE_ARMED_STATUS_FAILCLOSED /f.
set ENSURE_ARMED_STATUS_FAILCLOSED=1
if "%EXITCODE%"=="87" (
    set /a RELOGIN_BURSTS+=1
    echo [!date! !time!] exit 87: not-logged-in ? relogin cycle !RELOGIN_BURSTS!/3 >> "%RUNLOG%"
    if !RELOGIN_BURSTS! GEQ 4 (
        echo [!date! !time!] 3 relogin cycles failed ? cooling down 10 min before next try >> "%RUNLOG%"
        echo Three relogin cycles failed. Cooling down 10 minutes...
        ping -n 601 127.0.0.1 >nul
        set /a RELOGIN_BURSTS=0
    )
    REM FX-1210-ALLMEMBER: with the gate armed it replaces ensure_armed --mode exit87 here, which
    REM returns at once when state\ensure_armed.disable exists. The typed-login caps are shared.
    set "AM_FALLBACK="
    if not defined ALLMEMBER_ON set "AM_FALLBACK=1"
    if defined ALLMEMBER_ON (
        echo [!date! !time!] ALLMEMBER gate: all_members.py --phase exit87 >> "%RUNLOG%"
        "%PYTHON%" tools\ops\all_members.py --phase exit87 --runlog "%RUNLOG%"
        set "AM_RC=!ERRORLEVEL!"
        echo [!date! !time!] ALLMEMBER gate done code=!AM_RC! >> "%RUNLOG%"
        if not "!AM_RC!"=="0" if not "!AM_RC!"=="20" set "AM_FALLBACK=1"
        if defined AM_FALLBACK echo [!date! !time!] ALLMEMBER gate FAILED with code !AM_RC! -- falling back to ensure_armed exit87 and the pre-gate relogin pass >> "%RUNLOG%"
        if not defined AM_FALLBACK set "RELOGIN_NO_TYPED_LOGIN=1"
    )
    if defined AM_FALLBACK if "!ENSURE_ARMED_EXIT87!"=="1" (
        echo [!date! !time!] guest-account forced login: ensure_armed.py --mode exit87 >> "%RUNLOG%"
        "%PYTHON%" tools\ops\ensure_armed.py --mode exit87
        echo [!date! !time!] guest-account forced login done code=!ERRORLEVEL! >> "%RUNLOG%"
    )
    if exist "%~dp0config\target_accounts.json" (
        echo [!date! !time!] account relogin: relogin_one.py all >> "%RUNLOG%"
        "%PYTHON%" relogin_one.py all
        echo [!date! !time!] account relogin done code=!ERRORLEVEL! >> "%RUNLOG%"
    )
    set "RELOGIN_NO_TYPED_LOGIN="
    if defined ALLMEMBER_ON if not defined AM_FALLBACK (
        echo [!date! !time!] ALLMEMBER gate: all_members.py --phase dead >> "%RUNLOG%"
        "%PYTHON%" tools\ops\all_members.py --phase dead --runlog "%RUNLOG%"
        echo [!date! !time!] ALLMEMBER dead phase done code=!ERRORLEVEL! >> "%RUNLOG%"
    )
) else (
    set /a RELOGIN_BURSTS=0
)

echo app.py exited (code=%EXITCODE%). Restarting in 10s -- press Ctrl+C to stop.
REM `timeout` returns instantly when stdin isn't a true console (some launch
REM contexts) ? caused a 0.27s/relaunch crash-loop on 2026-05-22 that burned
REM through 5 relaunches in <2s and clashed on Chrome's --user-data-dir lock
REM (STATUS_DLL_INIT_FAILED). `ping` is the reliable batch-sleep idiom:
REM 11 pings at 1s intervals = ~10s, no console dependency.
ping -n 11 127.0.0.1 >nul
goto loop

:done
endlocal & exit /b 0
