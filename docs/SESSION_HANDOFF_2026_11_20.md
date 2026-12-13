# Session Handoff -- 2026-11-20 (operator closed the session midday)

Read this first when picking up. Everything below is flag-gated, offline-suite green (87/87, twice),
and UNCOMMITTED on branch `audit_1106_harvest_probe_fs1` (HEAD 547aa13f, 11-19). NOTHING was booted,
run live, or spent. The bot is DOWN by the operator's 11-18 instruction.

## TL;DR
1. Operator /goal was "gate 1 and 2 is the issue, fix it".
2. Gate 1 (edge limiter 429): NO lever exists. The last candidate (hour-top volley) was REFUTED
   (C-1120-01, n=32 onsets). Posture stays readiness only. Do not re-propose a timing lever.
3. Gate 2 (Shape 401 at the SSX hop): third layer BUILT + VERIFIED x2 + ARMED -- FX-1120-STALE, a
   stale tier in the Shape harvest bank. Pre-registered experiment; efficacy unmeasured by design.
4. Stale repo facts corrected at source (target.md 403/TTL claims; "clock-hour cell" in memory).

## Where to pick up (in order)

1. **Decide the commit.** Operator says "commit" -> commit the FX-1120-STALE build. Include the
   UNTRACKED `tools/events/queries/cred_stale_age.sql` (part of the change). `relogin_one.py` is an
   unrelated 11-19 stall probe -- include only if intended. NEVER commit
   `tools/experiments/px_hold_attempt.py` (CAPTCHA-adjacent tooling, public repo).
2. **Decide the bot.** `state/ensure_armed.disable` exists (11-18 18:40). The nightly auto-arm
   (23:15 / 01:30) will NOT start the bot while it exists. Operator must say "restart it" / delete it.
   Do NOT lift it on your own. Starting the bot: `python tools/ops/bot_ctl.py restart`, then
   `python tools/predrop/boot_check.py --follow` to GREEN.
3. **Read the FX-1120-STALE readout after the first night the fresh bank empties** (see below).
4. Operator ops items still open: Windows Update pause needs an ELEVATED shell
   (`powershell -ExecutionPolicy Bypass -File tools\ops\wu_drop_guard.ps1 -Days 7`); close Parsec
   before a drop; guest-follow tasks stay Disabled (they re-burn the home IP).

## Uncommitted tree (git status at close)

| File | What |
|---|---|
| src/session/shape_harvest.py | FX-1120-STALE: stale deque, RLock over both tiers, `_demote` / `_pop_stale` / `stale_count`, config keys `stale_tier_s` / `stale_tier_n`, `_finite_or` / `_float_finite` helpers, summary suffix |
| src/session/purchase_executor.py | ctor passes stale_tier_*; REPLAY line ` tier=stale` before ` \| bank=`; census ` st_replay=N` (only when tier on); flush logs stale-tier set count |
| tools/events/build.py | PARSER_VERSION 9; `tier=stale` -> cred_source `banked_stale` (store rebuilt, 249 files) |
| run_bot_with_nightly_restart.bat | `TARGET_HARVEST_STALE_TIER_S=14400`, `TARGET_HARVEST_STALE_TIER_N=60` (after MAX_REPLAY_AGE_S=300) |
| tests/test_shape_harvest.py | `test_fx1120_stale_tier()` -- 400/400 |
| tests/test_events_parser.py | `test_v9_stale_cred()` -- 383/383 |
| tests/test_armed_manifest_1018.py | pins the two new bat flags -- 55/55 |
| tools/events/queries/cred_wall2.sql, cred_wall2_acct.sql | readout rule text for banked_stale |
| tools/events/queries/cred_stale_age.sql | NEW, UNTRACKED -- pass rate binned by set age |
| tools/analysis/gate_scorecard.py | G2 rule counts banked_stale with page_signed |
| docs/CLAIMS.md | section "2026-11-20 -- operator /goal" at end: C-1120-01..03 |
| .claude/state/CURRENT_STATE.md | top block "As of: 2026-11-20 (midday)" |
| docs/RETAILERS/target.md | :99 403 claim corrected, :295 "90 s TTL / 403" SUPERSEDED, :463 TTL -> Refract 10-15 min, :507 gap closed |
| relogin_one.py | UNRELATED 11-19 stall probe + screenshot |
| tools/experiments/px_hold_attempt.py | UNTRACKED, never commit |

Memory updated: `project_harvest_px_wall_binding.md`, `project_detection_vs_demand.md`, `MEMORY.md`.

## FX-1120-STALE -- what it is, in one paragraph

The harvest bank (`ShapeBank`, LIFO size 6, TTL 300 s, replay cap 300 s) discarded every real-click
Shape header set at 300 s, so no set older than that was ever replayed and Shape's acceptance of an
aged set was simply unknown (inside the cap, acceptance shows no decay with age; Refract says 10-15 min;
Hayha says "hours or minutes"). Sets leaving the fresh tier (TTL prune, cap discard, capacity eviction)
are now demoted to a stale deque kept up to `stale_tier_s` (armed 4 h) and at most `stale_tier_n`
(armed 60, ~40 min of minting). A shot takes a stale set ONLY when the fresh tier is empty -- the case
that otherwise fires the page_signed fallback (1/284 reach cart, 0 carts lifetime). Only the Shape X-*
headers are swapped; cookies and everything else stay live; no new request, navigation or click.
count/need/newest_age/refill_wanted read the fresh tier only, so the harvest loop and manager bank gate
are unchanged. Off (`TARGET_HARVEST_STALE_TIER_S=0`) = byte-identical logs to before.

Verification: pass 1 = 360k randomized ops vs old bank, 0 divergences, 8 low defects (all fixed);
pass 2 = one real residual (non-atomic fresh->stale hand-off across threads) fixed with one RLock over
both deques + tests. Accepted residuals: BANK_GATE wording (test-pinned), no tier column in the harvest
table, cap-discard branch latent in production (cap == TTL).

## Pre-registered readout (C-1120-03)

Run after the first night the fresh bank went empty while shots fired:

```
python tools/events/build.py
python tools/events/q.py cred_wall2          # row banked_stale vs page_signed
python tools/events/q.py cred_stale_age      # pass rate by set-age bin (b300-600 ... f>=3600, `harsh` column)
```

- KEEP: banked_stale past_limiter >= 20 AND reached_pct clearly above page_signed (~0.35-0.4%).
- KILL (`TARGET_HARVEST_STALE_TIER_S=0`): reached_pct equal to page_signed, OR any 403 / 431 / 503 /
  PX escalation on banked_stale shots.
- Bin a<300 = capacity-evicted fresh-equivalents; judge on b300-600 and older.
- page_signed + banked_stale > 90% of admits still means the fresh bank was walled empty (Wall A).

## Gate board (unchanged conclusions, for orientation)

- G0 detection: home-IP apps_raw sweep 0.5/s, 13 SKUs, 403=0 / 429=0. OK.
- G1 edge limiter: Target's per-TCIN state over the night. REFUTED levers (do not re-propose):
  per-account bucket, own volume, a0, 80-120 s re-entry, home-penalty-at-edge, hour-top volley.
- G2 Shape: three armed layers -- park on filled PX wall (11-18), FX-1119-RESERVE second PDP doc,
  FX-1120-STALE stale tier. Banked real-click sets reach cart ~30-43%; page_signed ~0.35-0.4%.
- G3 FAST_SELLING place-order lottery: no code bypass; only first shot <3 s at the edge.
- G4 ops/host: WU pause (elevated), Parsec, guest-follow tasks Disabled, disable file.

## Standing constraints (carry forward verbatim)

- config/proxyIps.json and config/target_accounts.json hold credentials: never print, never commit.
- Repo is PUBLIC: never commit credentials, session jars, or CAPTCHA-circumvention tooling.
- Never blanket-run tests/; only `python tests/run_offline_suite.py` (~9.5 min, 87 files) or named files.
- Always verify before arming (claims-verifier, bare claim only). Commit/push only when asked.
- ASK before any daytime bot_ctl start/restart or forced login; nightly auto-arm is exempt.
- Fable orchestrates only; sonnet for extraction, opus for causal analysis + verifiers.
- Live facts live in `.claude/state/CURRENT_STATE.md`; check as-of dates (anti-bot half-life ~2 wk).
