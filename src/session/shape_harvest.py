#!/usr/bin/env python3
"""Real-click Shape sensor harvesting + banked replay (2026-09-03).

WHY (docs/FAILURES.md 08-28 + the 09-03 vendor research, memory
`reference_target_winning_bot_architecture_2026`): every hot-SKU window since
08-07 died 100% `401 _ERR_AUTH_DENIED` on the shots that passed the edge
limiter. Winning Target bots (Refract / Stellar / Hidden AIO / Shikari) never
sign a programmatic request: a HARVESTER drives Target's real add-to-cart on an
in-stock product, intercepts the outgoing `cart_items` POST, saves the Shape
header set that genuine interaction produced, and tasks REPLAY one banked set per
shot ("each protected request consumes one cookie"; bank ~3/task; TTL 5-15 min).
Our shot is an in-page `fetch()` re-signed by the Shape VM of a tab parked on
/account with zero interaction: the byte-audit found our main-tab ATC has carried
the `-a0` behavioral chunk 0 / 53,950 times and we have never once fired a real
page-button add. This module closes exactly that gap, flag-gated:

  * a HARVEST tab per identity parks on an in-stock PDP (TARGET_HARVEST_TCINS)
    and performs a human-trajectory CDP click on the real Add-to-cart button;
  * the tab's CDP interceptor captures the page-signed header set and FAILS the
    request (BlockedByClient) before it leaves Chrome -> nothing lands, the
    single-use Shape uuid is unspent, the set goes into a small LIFO bank;
  * on the MAIN tab, the fast-lane ATC POST is paused at the request stage and
    `Fetch.continueRequest` swaps the page-signed `X-<prefix>-*` headers for the
    freshest banked set (this rewrite happens AFTER the in-page hook, so unlike
    header injection into fetch() -- inert since 07-10 -- it reaches the wire);
  * a boot self-test replays banked sets on the warmup tab's dummy POST and
    auto-disables replay for the run if the server rejects them, so a broken
    mechanism can never make the night worse than the proven page-signed path.

Pure helpers here are browser-free (unit-tested in tests/test_shape_harvest.py);
zendriver is imported lazily inside the async functions only.

Flags (all read at executor init; bat pins them):
  TARGET_SHAPE_HARVEST=1        master switch (default 0 = exact prior behaviour)
  TARGET_HARVEST_TCINS=a,b,c    in-stock, ship-eligible, CHEAP PDP TCINs to click
  TARGET_HARVEST_BANK=3         banked sets per identity
  TARGET_HARVEST_TTL_S=300      banked set max age
  TARGET_HARVEST_INTERVAL_S=40  idle cadence when the bank is full (jittered)
  TARGET_HARVEST_REPLAY=1       swap banked headers onto main-tab ATC shots
  TARGET_HARVEST_SELFTEST=1     boot replay self-test on the warmup dummy POST
  TARGET_HARVEST_IN_WINDOW=1    keep refilling while a purchase is live

2026-09-16 hot-sku plan P8 (HV-1), every flag default OFF = exact prior behaviour:
  TARGET_HARVEST_SKIP_DISABLES_REPLAY=1  a TARGET_HARVEST_SKIP account also turns banked
                                replay (and so the manager's bank gate) off -- its bank
                                can never fill, so the gate was a dead 8 s wait
  TARGET_HARVEST_MISS_PROBE=1   on the first buttonless load per navigation, snapshot the
                                page (PX markers + buttons/fulfilment/text/hint), log
                                `MISS-PROBE`, capped screenshots; a HUMAN challenge parks
                                the harvest tab (no nav, no click) for PX_PARK_S
  TARGET_HARVEST_MISS_SHOTS_MAX=10  MISS-PROBE screenshots per run (0 = none)
  TARGET_HARVEST_PX_PARK_S=300  harvest park after a PX verdict on the harvest tab
  TARGET_HARVEST_MISS_RENAV_LIVE=1  BUILT, NOT ARMED: a buttonless page may be re-navigated
                                while a purchase is live (never during a won-cart loop or a
                                held cart); also arms the bad-load back-off below
  TARGET_HARVEST_BADLOAD_BACKOFF_S=300  3 buttonless loads within 600 s -> no harvest nav
                                or click for this long (renav flag only)
  TARGET_HARVEST_FLUSH_ON_RELAUNCH=1  banked sets minted by a killed Chrome are dropped
                                (ShapeBank.clear) instead of replayed on the new one

2026-10-14 FX-1014-PXRENAV, default OFF = exact prior behaviour:
  TARGET_HARVEST_PX_RENAV=1     a SECOND PX verdict on the same harvest document loads the
                                next decoy PDP instead of parking on it again (never while
                                a purchase is live or a won-cart loop runs)
  TARGET_HARVEST_PX_PARK_MAX_S=3600  each newly challenged document parks PX_PARK_S x 2^(n-1)
                                up to this cap (n = challenged documents since the last capture)
  TARGET_HARVEST_PX_RENAV_MAX_PER_H=3  PX re-navigations per rolling hour (else park in place)
"""
from __future__ import annotations

import math
import os
import random
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #
_ENV_MASTER = "TARGET_SHAPE_HARVEST"

# FX-1118-BROWSE: default "browse" pages the harvest cycles through (homepage + two generic
# searches) to diversify our IP's navigation graph away from only-deep-PDP hits. Generic, no
# TCIN/category-code needed. Override with TARGET_HARVEST_BROWSE_URLS (comma-separated).
DEFAULT_BROWSE_URLS = [
    "https://www.target.com/",
    "https://www.target.com/s?searchTerm=paper+towels",
    "https://www.target.com/s?searchTerm=snacks",
]


def is_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    e = os.environ if env is None else env
    return str(e.get(_ENV_MASTER, "0")).strip() == "1"


def harvest_tcins(env: Optional[Dict[str, str]] = None) -> List[str]:
    e = os.environ if env is None else env
    raw = str(e.get("TARGET_HARVEST_TCINS", "") or "")
    out: List[str] = []
    for tok in raw.replace(";", ",").split(","):
        tok = tok.strip()
        if tok.isdigit() and tok not in out:
            out.append(tok)
    return out


def harvest_skip(env: Optional[Dict[str, str]] = None) -> List[str]:
    """Account ids (lowercased) that should NOT run the harvest loop — they fire
    page-signed shots instead. Mirrors TARGET_FP_CHROMIUM_SKIP. 2026-09-04: worker
    1 (primary) shares the global event loop with the 16-IP stock sweep, so its
    CDP Input.dispatchMouseEvent times out under sweep load (18/18 clicks failed
    live); skipping it stops that contention with its real purchase shots."""
    e = os.environ if env is None else env
    raw = str(e.get("TARGET_HARVEST_SKIP", "") or "")
    return [t.strip().lower() for t in raw.replace(";", ",").split(",") if t.strip()]


def enabled_for(account_id: Optional[str], env: Optional[Dict[str, str]] = None) -> bool:
    """Master switch AND this account is not in TARGET_HARVEST_SKIP."""
    if not is_enabled(env):
        return False
    return (account_id or "").strip().lower() not in harvest_skip(env)


def _int(e, key, default, lo, hi):
    try:
        v = int(str(e.get(key, default)).strip())
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _float(e, key, default, lo, hi):
    try:
        v = float(str(e.get(key, default)).strip())
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _finite_or(v, default):
    """nan / inf must mean the default, never a bound: fed to a min/max clamp, nan compares False
    and returns the bound and inf clamps to the maximum, i.e. garbage would ARM a knob at its max."""
    try:
        return float(v) if math.isfinite(float(v)) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _float_finite(e, key, default, lo, hi):
    """_float with the finiteness check BEFORE the clamp (see _finite_or)."""
    try:
        v = _finite_or(str(e.get(key, default)).strip(), default)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def config(env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    e = os.environ if env is None else env
    return {
        "enabled": is_enabled(e),
        "tcins": harvest_tcins(e),
        "bank": _int(e, "TARGET_HARVEST_BANK", 3, 1, 10),
        "ttl_s": _float(e, "TARGET_HARVEST_TTL_S", 300.0, 30.0, 900.0),
        # 2026-11-20 FX-1120-STALE (default 0 = OFF = byte-identical bank). A second, STALE tier of the
        # bank: sets that leave the fresh tier (TTL / replay cap / capacity eviction) are kept until they
        # are stale_tier_s old (counted from mint) and used ONLY when the fresh tier has nothing -- the shot that would
        # otherwise go page_signed (reaches the cart service 1/284 = ~0.4% home lifetime, 1/45 since 09-20;
        # 0 carts ever) carries an aged real-click
        # set instead. WHY: on 11-06 the harvest minted ~470 sets 02:00-04:59, a PX wall stopped it at
        # 04:34, the bank was empty within 300 s, and the 258 shots the edge admitted 05:00-07:59 ALL
        # fired page_signed -> 0 carts. Whether Shape accepts a set older than 300 s is UNMEASURED on
        # Target (no set older than 299 s has ever been replayed; inside the cap acceptance shows no
        # decay by age: <60 s 46/170, 60-120 s 10/23, 120-180 s 5/11). External evidence is split:
        # Refract "usually 10-15 minutes ... 10 minutes is our safe maximum" / "set expiry 300-600 s";
        # Hayha "no specific expiration ... hours or even minutes" (docs/CLAIMS.md C-1120-02). So this is
        # a PRE-REGISTERED EXPERIMENT, not a proven fix: stale replays log ` tier=stale` on the REPLAY line
        # and the event store files them as cred_source=banked_stale, so cred_wall2 reads their Shape
        # pass rate by age against page_signed (the control they replace). Fresh sets are always
        # preferred; harvest refill logic reads the fresh tier only (count/need/newest_age unchanged);
        # a Chrome relaunch flushes both tiers. Kill: TARGET_HARVEST_STALE_TIER_S=0.
        "stale_tier_s": _float_finite(e, "TARGET_HARVEST_STALE_TIER_S", 0.0, 0.0, 43200.0),
        "stale_tier_n": _int(e, "TARGET_HARVEST_STALE_TIER_N", 12, 1, 60),
        # 2026-12-17 FX-1217-REFUND (default OFF = byte-identical bank). A main-tab shot the EDGE limiter
        # refused (429 + tgt-cart-error-key ERR_A2C_TCIN_RATE_LIMITED + no x-ssx-hop, proven on THAT shot's
        # own response) probably never reached Shape, so its banked set is handed back and kept as a last
        # resort (after never-used fresh sets, before the stale tier). INFERRED, not proven, that the set
        # was unspent. ts is never renewed; at most refund_max_uses sends per set; refund_n sets held.
        "refund": str(e.get("TARGET_HARVEST_REFUND_LIMITED", "0")).strip() == "1",
        "refund_max_uses": _int(e, "TARGET_HARVEST_REFUND_MAX_USES", 3, 1, 10),
        "refund_n": _int(e, "TARGET_HARVEST_REFUND_N", 30, 1, 60),
        "interval_s": _float(e, "TARGET_HARVEST_INTERVAL_S", 40.0, 10.0, 600.0),
        # 2026-11-18 FX-1118-QUIET: restrict harvest to a daily ACTIVE window (local "HHMM-HHMM",
        # may wrap midnight) so it does NOT maintain a hot bank 24/7 -- the 24/7 PDP traffic is what
        # burned the home IP's PX reputation (6944 wall-retries on 11-18). Outside the window the loop
        # idles: no nav, no click (but NEVER while a purchase is live -- an unexpected drop still
        # harvests). Empty = always active (exact prior behaviour). All observed drops are 02:00-07:14,
        # so quieting the dead midday hours (e.g. active "1800-1000" -> quiet 10:00-18:00) cuts the
        # baseline footprint with no drop-coverage cost.
        "active_window": str(e.get("TARGET_HARVEST_ACTIVE_WINDOW", "")).strip(),
        # 2026-11-18 FX-1118-BROWSE: the harvest otherwise DIRECT-loads only the same few decoy PDPs
        # (target.com/p/-/A-<tcin>) forever, with no homepage/search/category -- an unnatural navigation
        # graph that PX behavioral scoring flags, distinct from raw volume. With browse_mix on, every
        # Nth (browse_every) harvest cycle instead does a "browse" nav through a rotating pool of normal
        # site pages (homepage / search), then lands back on a decoy PDP, so our IP's request stream looks
        # like a shopper moving around the site rather than a scraper hitting 3 deep URLs. OFF by default
        # (arm + MEASURE post-recovery; it adds page loads, so it only helps a CLEAN IP stay clean).
        "browse_mix": str(e.get("TARGET_HARVEST_BROWSE_MIX", "0")).strip() == "1",
        "browse_every": _int(e, "TARGET_HARVEST_BROWSE_EVERY", 4, 1, 50),
        "browse_urls": [u.strip() for u in str(e.get("TARGET_HARVEST_BROWSE_URLS", ",".join(DEFAULT_BROWSE_URLS))).split(",") if u.strip()],
        "replay": str(e.get("TARGET_HARVEST_REPLAY", "1")).strip() != "0",
        "selftest": str(e.get("TARGET_HARVEST_SELFTEST", "1")).strip() != "0",
        "in_window": str(e.get("TARGET_HARVEST_IN_WINDOW", "1")).strip() != "0",
        "skip": harvest_skip(e),
        # 2026-09-09 hidden-tab root cause (see human_click): probe visibility and
        # re-activate the harvest tab before each click; abort a click as soon as
        # one mouse move stalls (0 = never abort).
        "vis_guard": str(e.get("TARGET_HARVEST_VIS_GUARD", "1")).strip() != "0",
        "move_abort_ms": _int(e, "TARGET_HARVEST_MOVE_ABORT_MS", 2500, 0, 20000),
        # 2026-09-09 audit #10: select the Shipping fulfillment cell once per PDP nav
        # so the harvested add is a SHIPPING add (captures were STORE_PICKUP).
        "prefer_shipping": str(e.get("TARGET_HARVEST_PREFER_SHIPPING", "1")).strip() != "0",
        # 2026-09-13 (09-11 forensics, docs/FAILURES.md): EVERY historical win used a
        # SMALL first-click Shape set (no -a0). A long-lived harvest tab piles synthetic
        # click/move telemetry into the sensor until it overflows the 7,900-char -a
        # chunk into -a0 (~13 min after each page load); those bloated sets went 0/14
        # on limiter-passing shots on 09-11 and trip the edge's 431 header cap, while
        # the night's only 201 rode a set captured 2 s after a PDP reload. fresh_page
        # reloads the PDP before every harvest click so each banked set is a
        # first-click set. Kill: TARGET_HARVEST_FRESH_PAGE=0 (exact prior behaviour).
        "fresh_page": str(e.get("TARGET_HARVEST_FRESH_PAGE", "0")).strip() == "1",
        # Reloads are also allowed while a purchase is live (wave re-entries 55-70 s
        # apart need fresh sets too); =0 keeps the "never navigate mid-purchase" rule.
        "fresh_page_live": str(e.get("TARGET_HARVEST_FRESH_PAGE_LIVE", "1")).strip() != "0",
        # Never reload more often than this (a PDP load is real traffic on the exit).
        "fresh_page_min_gap_s": _float(e, "TARGET_HARVEST_FRESH_PAGE_MIN_GAP_S", 15.0, 0.0, 600.0),
        # At shot time prefer the freshest replayable set WITHOUT -a0 over a fresher
        # bloated one (belt-and-braces next to fresh_page).
        "prefer_no_a0": str(e.get("TARGET_HARVEST_PREFER_NO_A0", "0")).strip() == "1",
        # 2026-09-16 hot-sku plan P8 (HV-1). All default OFF (see module docstring).
        # 09-16: alt-1's harvest PDP came back buttonless on 25/166 drop-hour loads
        # (2/700 otherwise) and nothing recorded WHAT the page was; a no-op live
        # rotate + a click-gated reload left it stuck 71.9 min; 49 x 8 s bank-gate
        # waits; TARGET_HARVEST_SKIP left replay + the gate on; a replayed set was
        # minted by the Chrome killed 3 s earlier (verdicts H-01/02/03/06, INFRA-4).
        "skip_disables_replay": str(e.get("TARGET_HARVEST_SKIP_DISABLES_REPLAY", "0")).strip() == "1",
        "miss_probe": str(e.get("TARGET_HARVEST_MISS_PROBE", "0")).strip() == "1",
        "miss_shots_max": _int(e, "TARGET_HARVEST_MISS_SHOTS_MAX", 10, 0, 100),
        "px_park_s": _float(e, "TARGET_HARVEST_PX_PARK_S", 300.0, 30.0, 3600.0),
        "miss_renav_live": str(e.get("TARGET_HARVEST_MISS_RENAV_LIVE", "0")).strip() == "1",
        "badload_backoff_s": _float(e, "TARGET_HARVEST_BADLOAD_BACKOFF_S", 300.0, 30.0, 3600.0),
        "flush_on_relaunch": str(e.get("TARGET_HARVEST_FLUSH_ON_RELAUNCH", "0")).strip() == "1",
        # 2026-10-14 FX-1014-PXRENAV (default OFF = exact prior behaviour). While the probe
        # keeps reading a HUMAN challenge the parked tab is never re-navigated: 10-09 three
        # accounts re-probed one challenged document 139 times over ~4 h and never banked
        # again. A challenge CAN clear in place (10-05: two accounts after one park), so the
        # first park stays; a SECOND verdict on the same document loads the next decoy
        # instead of parking on it again. Parks double per challenged document (base
        # PX_PARK_S, cap PX_PARK_MAX_S); at most PX_RENAV_MAX_PER_H such loads per hour.
        "px_renav": str(e.get("TARGET_HARVEST_PX_RENAV", "0")).strip() == "1",
        "px_park_max_s": _float(e, "TARGET_HARVEST_PX_PARK_MAX_S", 3600.0, 30.0, 14400.0),
        "px_renav_max_per_h": _int(e, "TARGET_HARVEST_PX_RENAV_MAX_PER_H", 3, 1, 20),
        # 2026-11-14 FX-1114-PXRECONFIRM (default OFF in code; ARMED =1 in the bat; kill =0).
        # Re-read the DOM after px_reconfirm_delay_s before parking on a container-only
        # verdict: a persistent strong marker parks, a placeholder that clears does not.
        # Ported from the lane harvester (shape_harvester.py:534-543).
        # CORRECTION 2026-11-19: the 11-14 premise "11-06 was a placeholder flash on a
        # 'Product not found' decoy" is WRONG -- the 11-06 MISS-PROBE screenshots show a real
        # "Quick verification / Press & hold" card (same PX reference id on 10 identical shots);
        # the title was the PDP shell under the block page. 11-06 drained the bank because a
        # REAL wall parked the harvest for ~5 h (escalating to 3600 s) with nothing minting,
        # not because of a false park. See px_challenge.px_verdict_is_strong and FX-1119-RESERVE.
        "px_reconfirm": str(e.get("TARGET_HARVEST_PX_RECONFIRM", "0")).strip() == "1",
        "px_reconfirm_delay_s": _float(e, "TARGET_HARVEST_PX_RECONFIRM_DELAY_S", 2.5, 0.5, 10.0),
        # 2026-11-16 (C-1116-01): treat a POPULATED #px-captcha (child iframe / full-viewport
        # card) as a STRONG wall, distinguishing the real 11-16 Press & Hold from the 11-06
        # flash. OFF by default -- the signal is logged first; arm only after a live boot shows
        # px_container_filled fires on a real wall and not on a flash.
        "px_filled_strong": str(e.get("TARGET_PX_FILLED_STRONG", "0")).strip() == "1",
        # 2026-11-19 FX-1119-RESERVE (default OFF = exact prior behaviour). WHY: on 11-06 the edge
        # limiter opened and admitted 273 shots, every one page-signed (0 carts), because the harvest
        # had been PX-parked for ~4.5 h and the bank was empty. The wall is applied when a PDP
        # DOCUMENT is loaded (11-18 probes: the PDP rendered fully -- title, 29 visible buttons,
        # fulfilment block -- with the challenge as a filled overlay), while the Shape sensor is
        # minted CLIENT-SIDE and the harvest interceptor fails the add before it leaves Chrome. So a
        # second, RESERVE PDP document loaded in clean time and never reloaded keeps minting banked
        # sets through a wall that only the primary's reloads keep hitting. HYPOTHESIS, not yet
        # measured (claims-verifier 2026-11-19): no walled night has a PDP document loaded before
        # the wall and clicked during it; what IS measured is that the warmup tab's freshly loaded
        # /cart documents kept firing cart POSTs through every wall, and that pre-fresh-page
        # documents (09-10/11) kept capturing across ~20+ clicks between reloads (reconstructed
        # ~423 captures at >=21 clicks; the logged clicks_since_nav field never exceeds 2). The
        # night's RESERVE log lines are the measurement. The reserve mints ONLY while
        # the primary is held (PX park / bad-load back-off), is refreshed (one PDP load) only in
        # clean time, and is marked dead -- never re-navigated -- when it shows a PX overlay, loses
        # its button, or two clicks produce no cart_items POST. Kill: TARGET_HARVEST_RESERVE=0.
        "reserve": str(e.get("TARGET_HARVEST_RESERVE", "0")).strip() == "1",
        # Re-load the reserve document this often (clean time only) so its sensor telemetry stays
        # small; one PDP load per identity per period.
        "reserve_refresh_s": _float(e, "TARGET_HARVEST_RESERVE_REFRESH_S", 1800.0, 300.0, 14400.0),
        # "Clean time" = the PRIMARY harvest captured within this many seconds and is not held.
        "reserve_clean_s": _float(e, "TARGET_HARVEST_RESERVE_CLEAN_S", 600.0, 60.0, 7200.0),
        # A dead reserve (walled / buttonless after its load) is retried no sooner than this.
        "reserve_retry_s": _float(e, "TARGET_HARVEST_RESERVE_RETRY_S", 600.0, 60.0, 7200.0),
        # A reserve set whose wire header total exceeds this is NOT banked (09-11: bloated -a0
        # sets drew the edge's 431 header cap; accepted replays since run 13,278-14,054 bytes,
        # a0=yes captures up to 15,016). 0 = no cap.
        "reserve_max_hdr_bytes": _int(e, "TARGET_HARVEST_RESERVE_MAX_HDR_BYTES", 15500, 0, 200000),
    }


# --------------------------------------------------------------------------- #
# FX-1119-RESERVE pure decisions (unit-tested; the executor only wires them)
# --------------------------------------------------------------------------- #
def reserve_refresh_due(now: float, reserve_nav_ts: float, reserve_dead: bool, last_try_ts: float,
                        last_primary_capture_ts: float, hold_reason: str, live: bool,
                        refresh_s: float, clean_s: float, retry_s: float) -> Tuple[bool, str]:
    """(due, why) -- may the reserve document be (re)loaded now? A load is the ONE thing that can
    put the reserve behind the wall, so it runs only in CLEAN time: the primary is not held, no
    purchase is live, and the primary harvest banked a set within `clean_s` (proof the IP is
    not walled right now). Then: no document yet -> due; a dead document -> due once `retry_s`
    has passed since the last attempt; a live document -> due once it is older than `refresh_s`.
    Pure; never raises."""
    if hold_reason:
        return False, f"held ({hold_reason})"
    if live:
        return False, "purchase live"
    if last_primary_capture_ts <= 0 or (now - last_primary_capture_ts) > clean_s:
        return False, "primary has not captured recently (not clean time)"
    if (now - last_try_ts) < retry_s and last_try_ts > 0 and (reserve_dead or reserve_nav_ts <= 0):
        return False, "retry gap"
    if reserve_nav_ts <= 0:
        return True, "no reserve document yet"
    if reserve_dead:
        return True, "reserve document dead -- retrying in clean time"
    if (now - reserve_nav_ts) >= refresh_s:
        return True, f"reserve document {now - reserve_nav_ts:.0f}s old (>= {refresh_s:.0f}s)"
    return False, "reserve document fresh"


def reserve_mint_wanted(hold_reason: str, reserve_alive: bool, bank_wants: bool) -> bool:
    """Wall-mode: click the reserve document iff the primary is held, the reserve is usable and
    the bank wants a set. Never while the primary is free (it mints fresh first-click sets)."""
    return bool(hold_reason) and bool(reserve_alive) and bool(bank_wants)


def reserve_set_ok(hdr_total_bytes: int, cap: int) -> bool:
    """False when a reserve-minted set is over the header-byte cap (0 = no cap)."""
    try:
        return int(cap) <= 0 or int(hdr_total_bytes) <= int(cap)
    except (TypeError, ValueError):
        return True


def in_harvest_window(active_window: str, now_local: Optional[time.struct_time] = None) -> bool:
    """True if the harvest should be ACTIVE now (FX-1118-QUIET). `active_window` is a local
    "HHMM-HHMM" range that may wrap midnight (e.g. "1800-1000" = active 18:00 through 10:00).
    Empty / malformed / start==end => always active (fail-open: a parse slip never silences
    harvest). Pure and testable; pass `now_local` (a time.struct_time) to test a fixed clock."""
    aw = (active_window or "").strip()
    if not aw or "-" not in aw:
        return True
    try:
        a, b = aw.split("-", 1)
        start = int(a[:2]) * 60 + int(a[2:4])
        end = int(b[:2]) * 60 + int(b[2:4])
    except (ValueError, IndexError):
        return True
    if not (0 <= start < 1440 and 0 <= end < 1440) or start == end:
        return True
    lt = now_local or time.localtime()
    cur = lt.tm_hour * 60 + lt.tm_min
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end          # wraps midnight


# --------------------------------------------------------------------------- #
# Shape header helpers (pure)
# --------------------------------------------------------------------------- #
_NON_SHAPE_X = {"x-application-name", "x-requested-with", "x-request-id", "x-api-key"}


def shape_prefix(headers: Dict[str, str]) -> Optional[str]:
    """Return the lowercase Shape header prefix, e.g. 'x-gyjwza5z-', from a
    header dict that carries `X-<id>-a` (the main sensor). None if absent."""
    for name in headers or {}:
        n = str(name).lower()
        if n in _NON_SHAPE_X or not n.startswith("x-"):
            continue
        parts = n.split("-")
        # x-<id>-a  (id = 6+ alnum chars); -a0 is accepted as an anchor too
        if len(parts) >= 3 and parts[-1] in ("a", "a0") and len(parts[1]) >= 6:
            return "-".join(parts[:-1]) + "-"
    return None


def sensor_a_len(headers: Dict[str, str], prefix: Optional[str] = None) -> int:
    """Length of the `X-<prefix>-a` sensor value (0 if absent). Four public
    captures of real Target adds show `-a` capped at 7,900 chars with `-a0`
    carrying only the overflow, and Target's current build mostly emits no
    -a0 at all -- so a missing -a0 next to a short -a is the normal shape of a
    genuine click, not a broken harvest (research 2026-09-09)."""
    p = prefix or shape_prefix(headers)
    if not p:
        return 0
    for k, v in (headers or {}).items():
        if str(k).lower() == p + "a":
            return len(str(v))
    return 0


def header_bytes(headers: Any, prefix: Optional[str] = None) -> Dict[str, int]:
    """Approximate wire size of a request header set (dict or (name, value) pairs):
    total = name + value + ': ' + CRLF per header, plus the Cookie value, the whole
    Shape X-* set and the -a / -a0 chunks on their own. 2026-09-13: Target's edge
    answered 431 (Request Header Fields Too Large) on 380 cart_items POSTs on 09-11,
    one of them a limiter-passing real shot, and the banked sensor is the only size
    knob we hold -- so every capture, replay and 431 now logs these numbers. Pure."""
    items = headers.items() if hasattr(headers, "items") else list(headers or [])
    hdrs = {str(k): str(v) for k, v in items}
    p = prefix or shape_prefix(hdrs)
    out = {"total": 0, "cookie": 0, "shape": 0, "a": 0, "a0": 0, "n": 0}
    for k, v in hdrs.items():
        out["total"] += len(k) + len(v) + 4
        out["n"] += 1
        kl = k.lower()
        if kl == "cookie":
            out["cookie"] += len(v)
        elif p and kl.startswith(p):
            out["shape"] += len(v)
            if kl == p + "a":
                out["a"] = len(v)
            elif kl == p + "a0":
                out["a0"] = len(v)
    return out


def shape_tokens(headers: Dict[str, str], prefix: Optional[str] = None) -> Dict[str, str]:
    """The `X-<prefix>-*` subset of `headers` (original casing preserved)."""
    p = prefix or shape_prefix(headers)
    if not p:
        return {}
    return {k: v for k, v in (headers or {}).items() if str(k).lower().startswith(p)}


def merge_replay_headers(request_headers: Dict[str, str],
                         banked_headers: Dict[str, str]) -> List[Tuple[str, str]]:
    """Build the full header list for `Fetch.continueRequest`.

    Every non-Shape request header (Cookie, UA, sec-ch-ua, Content-Type, ...)
    is kept verbatim and in place; the page-signed `X-<prefix>-*` tokens are
    replaced by the banked set (all of it, incl. `-a0` when present), inserted
    where the first page-signed token sat so header order barely moves. If the
    request carried no Shape tokens the banked set is appended. Never raises;
    returns the original headers unchanged when the bank set has no tokens."""
    req = dict(request_headers or {})
    bank_tokens = shape_tokens(banked_headers)
    if not bank_tokens:
        return list(req.items())
    req_prefix = shape_prefix(req)
    bank_prefix = shape_prefix(bank_tokens)
    out: List[Tuple[str, str]] = []
    inserted = False
    for k, v in req.items():
        kl = str(k).lower()
        is_shape = (bool(req_prefix and kl.startswith(req_prefix))
                    or bool(bank_prefix and kl.startswith(bank_prefix)))
        if is_shape:
            if not inserted:
                out.extend(bank_tokens.items())
                inserted = True
            continue
        out.append((k, v))
    if not inserted:
        out.extend(bank_tokens.items())
    return out


def is_edge_limiter_refusal(status: Any, resp_headers: Any) -> bool:
    """FX-1217-REFUND: True ONLY for status 429 + tgt-cart-error-key exactly ERR_A2C_TCIN_RATE_LIMITED
    + NO x-ssx-hop, read from the CDP response headers (a dict with lowercase names; not subject to
    CORS). An empty / missing / non-dict header set, FAST_SELLING / DCO keys, a combined key, 401, 424,
    5xx or anything unknown is False (= the set counts as spent). Pure; never raises."""
    try:
        if status != 429 or not isinstance(resp_headers, dict) or not resp_headers:
            return False
        hdrs = {str(k).lower(): v for k, v in resp_headers.items()}
        if "x-ssx-hop" in hdrs:
            return False
        return str(hdrs.get("tgt-cart-error-key") or "").strip().upper() == "ERR_A2C_TCIN_RATE_LIMITED"
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# The bank
# --------------------------------------------------------------------------- #
class ShapeBank:
    """LIFO bank of harvested header sets with TTL pruning."""

    def __init__(self, size: int = 3, ttl_s: float = 300.0,
                 stale_tier_s: float = 0.0, stale_tier_n: int = 12,
                 refund_max_uses: int = 0, refund_n: int = 30):
        self.size = max(1, int(size))
        self.ttl_s = float(ttl_s)
        self._items: Deque[Dict[str, Any]] = deque()
        self.harvested = 0
        self.replayed = 0
        self.expired = 0
        self.stale = 0           # sets discarded because they were past the replay cap
        # 2026-11-20 FX-1120-STALE: the stale tier (see config()). 0 = off = every path below is
        # byte-identical to the pre-11-20 bank; the deque simply never receives anything.
        self.stale_tier_s = min(43200.0, max(0.0, _finite_or(stale_tier_s, 0.0)))
        try:
            _n = int(_finite_or(stale_tier_n, 12.0)) if stale_tier_n is not None else 12
        except (TypeError, ValueError, OverflowError):
            _n = 12
        self.stale_tier_n = max(1, min(60, _n))
        self._stale: Deque[Dict[str, Any]] = deque()
        # The manager's race thread reads the bank (harvest_set_ready -> newest_age -> prune) while
        # the event loop pushes / pops, and prune now MOVES sets between tiers. One re-entrant lock
        # covers every mutation of BOTH deques (verifier R1: an unlocked pick-then-swap in prune let
        # two threads demote the same expired set twice, or re-demote a set after clear()). The
        # common shot path (fresh set present) costs one uncontended acquisition.
        self._lock = threading.RLock()
        self._stale_lock = self._lock          # alias kept for readers of the first build
        self.stale_tier_banked = 0      # sets demoted into the stale tier
        self.stale_tier_replayed = 0    # stale sets that rode a shot
        self.stale_tier_expired = 0     # stale sets dropped (age / capacity / flush)
        self.last_clear_stale = 0       # stale sets dropped by the most recent clear()
        # 2026-12-17 FX-1217-REFUND (TARGET_HARVEST_REFUND_LIMITED; refund_max_uses 0 = OFF = every path
        # below is byte-identical to the pre-12-17 bank). A set whose shot was refused by the EDGE
        # limiter (never reached Shape) is handed back via refund() and kept as a last resort: after
        # every never-used fresh set, before the stale tier. ts is never renewed.
        try:
            _mu = int(_finite_or(refund_max_uses, 0.0))
        except (TypeError, ValueError, OverflowError):
            _mu = 0
        self.refund_max_uses = 0 if _mu <= 0 else max(1, min(10, _mu))
        self.refund_on = self.refund_max_uses > 0
        try:
            _rn = int(_finite_or(refund_n, 30.0)) if refund_n is not None else 30
        except (TypeError, ValueError, OverflowError):
            _rn = 30
        self.refund_n = max(1, min(60, _rn))
        self._refunded: Deque[Dict[str, Any]] = deque()
        self._gen = 0                   # bumped by clear(): a set popped before it is never refunded after
        self.rf_banked = 0              # sets accepted back by refund()
        self.rf_replayed = 0            # refunded sets that rode a shot again
        self.rf_expired = 0             # refunded sets dropped (age / capacity / flush)

    # -- refunded tier (FX-1217-REFUND) --------------------------------------------------------
    def _to_stale_locked(self, it: Dict[str, Any], now: float) -> bool:
        """Insert `it` into the stale tier keeping it age-ordered (ts preserved). Caller holds _lock."""
        if self.stale_tier_s <= 0 or now - it["ts"] > self.stale_tier_s:
            return False
        it["tier"] = "stale"
        lst = list(self._stale)
        lst.append(it)
        lst.sort(key=lambda i: i["ts"])
        self._stale = deque(lst)
        self._prune_stale_locked(now)
        return any(i is it for i in self._stale)    # False when the prune just evicted this very set

    def _age_refunded_locked(self, now: float) -> None:
        """Refunded sets past the replay cap move to the stale tier (or are dropped). Caller holds _lock."""
        cap = self.max_replay_age()
        if not self.refund_on or cap <= 0 or not self._refunded:
            return
        keep = deque()
        for it in self._refunded:
            if now - it["ts"] <= cap:
                keep.append(it)
            elif not self._to_stale_locked(it, now):
                self.rf_expired += 1
        self._refunded = keep

    def _pop_refunded(self, now: float, prefer_no_a0: bool = False) -> Optional[Dict[str, Any]]:
        """The freshest refunded set within the replay cap (prefer_no_a0 as the fresh tier), or None."""
        with self._lock:
            self._age_refunded_locked(now)
            if not self._refunded:
                return None
            cands = sorted(self._refunded, key=lambda i: i["ts"], reverse=True)
            entry = None
            if prefer_no_a0:
                entry = next((i for i in cands if not i["a0"]), None)
            if entry is None:
                entry = cands[0]
            self._refunded.remove(entry)
            return entry

    def _pop_young_stale(self, now: float, prefer_no_a0: bool = False) -> Optional[Dict[str, Any]]:
        """FX-1217-REFUND: a NEVER-USED stale-tier set still inside the replay cap (a capacity-demoted
        set is as good as a fresh one) -- ahead of any refunded set. None while the tier is off."""
        if self.stale_tier_s <= 0:
            return None
        with self._lock:
            self._prune_stale_locked(now)
            cap = self.max_replay_age()
            grp = [k for k in range(len(self._stale) - 1, -1, -1)
                   if not self._stale[k].get("refunded") and (cap <= 0 or now - self._stale[k]["ts"] <= cap)]
            if not grp:
                return None
            idx = next((k for k in grp if not self._stale[k]["a0"]), grp[0]) if prefer_no_a0 else grp[0]
            entry = self._stale[idx]
            del self._stale[idx]
            entry["tier"] = "stale"
            self.stale_tier_replayed += 1
            return entry

    def refund(self, entry: Optional[Dict[str, Any]], now: Optional[float] = None) -> str:
        """Hand a popped set back after its shot was PROVEN refused by the edge limiter. Returns
        'refund' | 'stale' (kept) or 'off' | 'spent' | 'gen' | 'uses' | 'aged' (dropped). The set must
        have been popped by pop_fresh() since the last clear() and not already returned (one refund
        per pop). ts is preserved; uses already counts the send that was just refused."""
        if not self.refund_on or not isinstance(entry, dict):
            return "off"
        now = time.time() if now is None else now
        with self._lock:
            if not entry.get("out"):
                return "spent"
            entry["out"] = False
            if entry.get("gen") != self._gen:
                self.rf_expired += 1
                return "gen"
            if int(entry.get("uses", 0)) >= self.refund_max_uses:
                self.rf_expired += 1
                return "uses"
            age = now - entry["ts"]
            cap = self.max_replay_age()
            entry["refunded"] = True
            if cap <= 0 or age <= cap:
                entry["tier"] = "refund"
                self._refunded.append(entry)
                while len(self._refunded) > self.refund_n:
                    self._refunded.remove(min(self._refunded, key=lambda i: i["ts"]))
                    self.rf_expired += 1
                if not any(i is entry for i in self._refunded):
                    return "aged"           # capacity just evicted this very set (it was the oldest)
                self.rf_banked += 1
                return "refund"
            if self._to_stale_locked(entry, now):
                self.rf_banked += 1
                return "stale"
            self.rf_expired += 1
            return "aged"

    # -- stale tier (FX-1120-STALE) ------------------------------------------------------------
    def _demote(self, entries, now: float) -> None:
        """Move sets that just left the fresh tier into the stale tier (oldest first so the
        deque stays age-ordered, freshest at the right). No-op while the tier is off."""
        if self.stale_tier_s <= 0 or not entries:
            return
        with self._lock:
            for it in sorted(entries, key=lambda i: i["ts"]):
                if it.get("tier") == "stale":
                    continue                    # already demoted (belt next to the lock: never twice)
                if now - it["ts"] > self.stale_tier_s:
                    self.stale_tier_expired += 1
                    continue
                it["tier"] = "stale"
                self._stale.append(it)
                self.stale_tier_banked += 1
            self._prune_stale_locked(now)

    def _prune_stale_locked(self, now: float) -> int:
        """Caller holds _lock."""
        if self.stale_tier_s <= 0 or not self._stale:
            return 0
        before = len(self._stale)
        self._stale = deque(i for i in self._stale if now - i["ts"] <= self.stale_tier_s)
        while len(self._stale) > self.stale_tier_n:
            if self.refund_on:              # FX-1217-REFUND: a refunded set goes before any never-used one
                _ri = next((k for k, i in enumerate(self._stale) if i.get("refunded")), None)
                if _ri is not None:
                    del self._stale[_ri]
                    continue
            self._stale.popleft()           # drop the OLDEST when over capacity
        dropped = before - len(self._stale)
        self.stale_tier_expired += dropped
        return dropped

    def _pop_stale(self, now: float, prefer_no_a0: bool = False) -> Optional[Dict[str, Any]]:
        """The least-aged stale set within stale_tier_s, or None (also None while the tier is off).
        prefer_no_a0 mirrors the fresh tier's rule: the least-aged set WITHOUT -a0 first."""
        if self.stale_tier_s <= 0:
            return None
        with self._lock:
            self._prune_stale_locked(now)
            if not self._stale:
                return None
            entry = None
            if self.refund_on:
                # FX-1217-REFUND: never-used sets before refunded ones; freshest first inside each group
                for _want_rf in (False, True):
                    _grp = [k for k in range(len(self._stale) - 1, -1, -1)
                            if bool(self._stale[k].get("refunded")) == _want_rf]
                    if not _grp:
                        continue
                    idx = next((k for k in _grp if not self._stale[k]["a0"]), _grp[0]) if prefer_no_a0 else _grp[0]
                    entry = self._stale[idx]
                    del self._stale[idx]
                    break
            elif prefer_no_a0:
                for idx in range(len(self._stale) - 1, -1, -1):
                    if not self._stale[idx]["a0"]:
                        entry = self._stale[idx]
                        del self._stale[idx]
                        break
            if entry is None:
                entry = self._stale.pop()       # LIFO: the least-aged stale set
            entry["tier"] = "stale"
            self.stale_tier_replayed += 1
            return entry

    def stale_count(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        if self.stale_tier_s <= 0:
            return 0
        with self._lock:
            if self.refund_on:
                self._age_refunded_locked(now)      # FX-1217-REFUND: aged refunded sets land here first
            self._prune_stale_locked(now)
            return len(self._stale)

    def prune(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            before = len(self._items)
            kept = deque()
            gone = []
            for i in self._items:
                (kept if now - i["ts"] <= self.ttl_s else gone).append(i)
            self._items = kept
            dropped = before - len(self._items)
            self.expired += dropped
            self._demote(gone, now)
            if self.refund_on:
                self._age_refunded_locked(now)      # FX-1217-REFUND
            return dropped

    def push(self, headers: Dict[str, str], meta: Optional[Dict[str, Any]] = None,
             now: Optional[float] = None) -> bool:
        toks = shape_tokens(headers)
        if not toks:
            return False
        now = time.time() if now is None else now
        with self._lock:
            self.prune(now)
            entry = {"headers": dict(headers), "tokens": toks, "ts": now,
                     "a0": any(str(k).lower().endswith("-a0") for k in toks),
                     "meta": dict(meta or {}), "tier": "fresh"}
            self._items.append(entry)
            gone = []
            while len(self._items) > self.size:
                gone.append(self._items.popleft())          # drop the OLDEST when over capacity
                self.expired += 1
            self._demote(gone, now)
            self.harvested += 1
            return True

    @staticmethod
    def max_replay_age() -> float:
        """TARGET_HARVEST_MAX_REPLAY_AGE_S (default 100 s; 0 = no cap). A set
        older than the Shape token-rotation window (~90-120 s) is likely dead
        on the wire even inside the 300 s bank TTL, and replaying a dead set
        makes the shot WORSE than a fresh page-signed one."""
        try:
            return max(0.0, float(os.environ.get("TARGET_HARVEST_MAX_REPLAY_AGE_S", "100")))
        except (TypeError, ValueError):
            return 100.0

    def pop_fresh(self, now: Optional[float] = None,
                  prefer_no_a0: bool = False) -> Optional[Dict[str, Any]]:
        if not self.refund_on:
            return self._pop_fresh(now, prefer_no_a0)
        with self._lock:                    # pop + use count + generation stamp are one step
            entry = self._pop_fresh(now, prefer_no_a0)
            if entry is not None:
                if entry.get("refunded"):
                    self.rf_replayed += 1
                entry["uses"] = int(entry.get("uses", 0)) + 1
                entry["out"] = True
                entry["gen"] = self._gen
            return entry

    def _pop_fresh(self, now: Optional[float] = None,
                   prefer_no_a0: bool = False) -> Optional[Dict[str, Any]]:
        now = time.time() if now is None else now
        with self._lock:
            self.prune(now)
            if not self._items:
                if self.refund_on:          # FX-1217-REFUND: young never-used stale, then refunded, then stale
                    got = self._pop_young_stale(now, prefer_no_a0) or self._pop_refunded(now, prefer_no_a0)
                    if got is not None:
                        return got
                return self._pop_stale(now, prefer_no_a0)     # FX-1120-STALE: None while the tier is off
            _max_age = self.max_replay_age()
            if prefer_no_a0:
                # 2026-09-13: the freshest REPLAYABLE set without -a0 (a first-click set)
                # beats a fresher bloated one; plain LIFO below when every replayable
                # set carries -a0. A stale-only bank still falls through to the discard.
                for idx in range(len(self._items) - 1, -1, -1):
                    it = self._items[idx]
                    if not it["a0"] and (_max_age <= 0 or (now - it["ts"]) <= _max_age):
                        del self._items[idx]
                        self.replayed += 1
                        return it
            if _max_age > 0 and (now - self._items[-1]["ts"]) > _max_age:
                # 2026-09-09 (audit finding #1): the freshest set is past the replay
                # cap, so every older one is too. Until today they STAYED in the bank,
                # which kept need()==0, so the loop never re-clicked and every shot
                # for ~200 s of each 300 s cycle went page-signed while logging
                # "bank EMPTY" at 3/3. Discard them so the refill fires.
                n = len(self._items)
                gone = list(self._items)
                self._items.clear()
                self._demote(gone, now)  # FX-1120-STALE: past the cap but maybe still usable
                got = (self._pop_young_stale(now, prefer_no_a0) or self._pop_refunded(now, prefer_no_a0)
                       if self.refund_on else None)
                if got is None:
                    got = self._pop_stale(now, prefer_no_a0)
                if got is None:
                    self.stale += n      # discarded (nothing usable came back): counted as stale, not expired
                return got
            entry = self._items.pop()          # LIFO: freshest set for the shot
            self.replayed += 1
            return entry

    def clear(self) -> int:
        """Drop every banked set (counted as expired) and return how many were
        dropped. 2026-09-16 HV-1 (TARGET_HARVEST_FLUSH_ON_RELAUNCH): sets minted
        by a Chrome that was just killed must not be replayed on its successor
        (INFRA-4: a 62 s-old set from the previous Chrome rode a real shot).
        FX-1120-STALE: the stale tier is flushed too (same Chrome, same rule);
        the return value counts the fresh tier only (callers log it as before)."""
        with self._lock:
            n = len(self._items)
            self._items.clear()
            self.expired += n
            ns = 0
            if self.stale_tier_s > 0:
                ns = len(self._stale)
                self._stale.clear()
                self.stale_tier_expired += ns
            self.last_clear_stale = ns
            if self.refund_on:              # FX-1217-REFUND: same Chrome, same rule; in-flight sets die too
                self.rf_expired += len(self._refunded)
                self._refunded.clear()
                self._gen += 1
            return n

    def refill_wanted(self, now: Optional[float] = None) -> bool:
        """True when the loop should click: room in the bank, OR the freshest
        set is already past HALF the replay cap -- so a fresh set is banked
        before the cap bites instead of after a shot finds nothing replayable."""
        now = time.time() if now is None else now
        if self.need(now) > 0:
            return True
        age = self.newest_age(now)
        cap = self.max_replay_age()
        return bool(cap > 0 and age is not None and age > cap * 0.5)

    def count(self, now: Optional[float] = None) -> int:
        self.prune(now)
        return len(self._items)

    def need(self, now: Optional[float] = None) -> int:
        return max(0, self.size - self.count(now))

    def newest_age(self, now: Optional[float] = None) -> Optional[float]:
        now = time.time() if now is None else now
        self.prune(now)
        if not self._items:
            return None
        return now - self._items[-1]["ts"]

    def summary(self, now: Optional[float] = None) -> str:
        age = self.newest_age(now)
        age_s = "-" if age is None else f"{age:.0f}s"
        s = (f"bank={self.count(now)}/{self.size} newest_age={age_s} "
             f"harvested={self.harvested} replayed={self.replayed} expired={self.expired} "
             f"stale={self.stale}")
        if self.stale_tier_s > 0:
            # FX-1120-STALE: appended ONLY while the tier is on (the pre-11-20 line is byte-identical
            # otherwise; the event-store BANK_TAIL regex reads the counters before this suffix).
            s += f" stale_tier={self.stale_count(now)}/{self.stale_tier_n} st_replayed={self.stale_tier_replayed}"
        if self.refund_on:
            # FX-1217-REFUND: appended ONLY while the flag is on (after any stale_tier suffix)
            s += f" refund_tier={len(self._refunded)}/{self.refund_n} rf_banked={self.rf_banked} rf_replayed={self.rf_replayed}"
        return s


# --------------------------------------------------------------------------- #
# Human-trajectory click (pure path generator + async dispatcher)
# --------------------------------------------------------------------------- #
def bezier_path(x0: float, y0: float, x1: float, y1: float,
                rng: Optional[random.Random] = None) -> List[Tuple[float, float, float]]:
    """Quadratic-Bezier pointer path from (x0,y0) to (x1,y1) as
    [(x, y, dt_seconds_before_this_move), ...]; last point == target.
    Originally ported from the (since-removed) Walmart executor's
    _realistic_click: velocity-weighted sin(pi*t) timing, perpendicular
    control-point bend, gaussian jitter."""
    rng = rng or random
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    offset_mag = min(80.0, max(15.0, dist * 0.18))
    if dist > 1.0:
        px, py = -dy / dist, dx / dist
    else:
        px, py = 0.0, 0.0
    sign = rng.choice((-1.0, 1.0))
    cp_x = (x0 + x1) / 2 + sign * offset_mag * px + rng.uniform(-offset_mag * 0.4, offset_mag * 0.4)
    cp_y = (y0 + y1) / 2 + sign * offset_mag * py + rng.uniform(-offset_mag * 0.4, offset_mag * 0.4)
    # TARGET_HARVEST_CLICK_MOVES bounds the intermediate moves (default 9 = the
    # natural path for any realistic distance). 2026-09-09 CORRECTION: the earlier
    # default of 2 was built on a wrong diagnosis ("the warmup interceptor
    # saturates the account browser's single CDP websocket"). zendriver gives
    # every tab its OWN websocket, the interceptor averaged <0.5 round trips/s,
    # and the 09-07 run log shows the real cause: every click failure streak
    # began right after a `[WARMUP] Opening warmup tab` (Target.createTarget =
    # a NEW FOREGROUND TAB in desktop Chrome, always), which pushed the harvest
    # tab into the background. Chromium queues mouseMoved as rAF-aligned input
    # and a hidden tab produces no frames, so each move is only released by the
    # 5 s fallback timer (kMaxRafDelay) -> ANY move count blows ANY sane budget.
    # Fewer moves never fixed that; keeping the harvest tab VISIBLE does (see
    # human_click's per-move timing + the executor's visibility guard).
    try:
        _cap = int(os.environ.get('TARGET_HARVEST_CLICK_MOVES', '9'))
    except (TypeError, ValueError):
        _cap = 9
    _cap = max(1, min(9, _cap))
    steps = max(1, min(_cap, int(dist / 80) + rng.randint(1, 3)))
    pts: List[Tuple[float, float, float]] = []
    for i in range(1, steps + 1):
        t = i / (steps + 1)
        bx = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cp_x + t ** 2 * x1 + rng.gauss(0, 0.6)
        by = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cp_y + t ** 2 * y1 + rng.gauss(0, 0.6)
        dt = 0.055 - 0.043 * math.sin(math.pi * t) + rng.uniform(-0.005, 0.012)
        pts.append((bx, by, max(0.004, dt)))
    pts.append((float(x1), float(y1), rng.uniform(0.03, 0.11)))   # settle + dwell
    return pts


class HarvestTabNotPainting(RuntimeError):
    """One CDP mouseMoved took longer than the abort threshold. Chromium queues
    mouseMoved as rAF-aligned input (MainThreadEventQueue::IsRafAlignedEvent);
    a tab that is not painting (background tab, minimized window) produces no
    main frame, so the event is released only by the 5 s fallback timer
    (kMaxRafDelay, "eg. Tab gets hidden"). A slow move is therefore a
    diagnosis — the tab must be re-activated — not something to wait out."""


# Runs in-page: visibilityState + whether ONE animation frame arrives within
# 700 ms. A painting tab answers in ~16-50 ms; a hidden tab never fires rAF.
VISIBILITY_PROBE_JS = """(() => new Promise((resolve) => {
    const t0 = performance.now();
    let done = false;
    const out = (raf_ms) => {
        if (done) return;
        done = true;
        resolve({vis: document.visibilityState, focus: document.hasFocus(), raf_ms: raf_ms});
    };
    try { requestAnimationFrame(() => out(Math.round(performance.now() - t0))); } catch (e) { out(-2); }
    setTimeout(() => out(-1), 700);
}))()"""


def visibility_verdict(info: Any) -> Tuple[str, str]:
    """('visible' | 'hidden' | 'stalled', detail) from a VISIBILITY_PROBE_JS
    result. hidden = document.visibilityState != 'visible' (background tab or
    minimized window -> re-activate); stalled = visible per the DOM but no
    animation frame within 700 ms (let the per-move abort decide)."""
    if not isinstance(info, dict):
        return ("stalled", f"probe returned {type(info).__name__}")
    vis = str(info.get("vis") or "?")
    try:
        raf = int(info.get("raf_ms", -1))
    except (TypeError, ValueError):
        raf = -1
    detail = f"vis={vis} raf_ms={raf} focus={'yes' if info.get('focus') else 'no'}"
    if vis != "visible":
        return ("hidden", detail)
    if raf < 0:
        return ("stalled", detail)
    return ("visible", detail)


async def human_click(tab, x: float, y: float,
                      start: Optional[Tuple[float, float]] = None,
                      stats: Optional[Dict[str, Any]] = None,
                      move_abort_ms: Optional[int] = None) -> Tuple[float, float]:
    """Move along a Bezier path and click (trusted CDP input events). Returns
    the final pointer position for the next call.

    `stats` (optional dict) receives 'sends': [(kind, ms), ...] as each CDP
    send completes, so a caller whose overall click budget expires still sees
    which sends finished and how long each took. `move_abort_ms` (default
    TARGET_HARVEST_MOVE_ABORT_MS=2500, 0 = off) raises HarvestTabNotPainting
    the moment ONE mouseMoved exceeds it — a painting tab acks a move in tens
    of ms, a hidden one only when Chromium's 5 s rAF fallback fires."""
    import asyncio
    from zendriver.cdp import input_ as cdp_input
    if move_abort_ms is None:
        try:
            move_abort_ms = int(os.environ.get('TARGET_HARVEST_MOVE_ABORT_MS', '2500'))
        except (TypeError, ValueError):
            move_abort_ms = 2500
    sends: List[Tuple[str, int]] = stats.setdefault('sends', []) if stats is not None else []

    async def _send(kind: str, cmd) -> None:
        t0 = time.monotonic()
        await tab.send(cmd)
        ms = int((time.monotonic() - t0) * 1000)
        sends.append((kind, ms))
        if kind == 'move' and move_abort_ms > 0 and ms > move_abort_ms:
            n_moves = sum(1 for k, _ in sends if k == 'move')
            raise HarvestTabNotPainting(
                f"mouseMoved #{n_moves} took {ms} ms (> {move_abort_ms} ms abort): "
                f"the harvest tab is not painting")

    sx, sy = start or (random.uniform(200, 900), random.uniform(150, 500))
    for bx, by, dt in bezier_path(sx, sy, x, y):
        await _send('move', cdp_input.dispatch_mouse_event(
            type_="mouseMoved", x=int(bx), y=int(by), pointer_type="mouse"))
        await asyncio.sleep(dt)
    await _send('press', cdp_input.dispatch_mouse_event(
        type_="mousePressed", x=x, y=y, button=cdp_input.MouseButton.LEFT,
        buttons=1, click_count=1, pointer_type="mouse"))
    await asyncio.sleep(random.uniform(0.06, 0.13))
    await _send('release', cdp_input.dispatch_mouse_event(
        type_="mouseReleased", x=x, y=y, button=cdp_input.MouseButton.LEFT,
        buttons=0, click_count=1, pointer_type="mouse"))
    return (x, y)


def click_stats_summary(stats: Optional[Dict[str, Any]]) -> str:
    """Compact per-send timing line for the log, e.g.
    'sends=5 moves=3 max_move_ms=18 press_ms=4 release_ms=3'."""
    sends = list((stats or {}).get('sends') or [])
    moves = [ms for k, ms in sends if k == 'move']
    press = [ms for k, ms in sends if k == 'press']
    rel = [ms for k, ms in sends if k == 'release']
    return (f"sends={len(sends)} moves={len(moves)} max_move_ms={max(moves) if moves else '-'} "
            f"press_ms={press[0] if press else '-'} release_ms={rel[0] if rel else '-'}")


# --------------------------------------------------------------------------- #
# PDP button finder (runs in-page; returns a JSON-able dict)
# --------------------------------------------------------------------------- #
FIND_ATC_BUTTON_JS = """(() => {
    const sels = [
        'button[data-test="shippingButton"]',
        'button[id^="addToCartButtonOrTextIdFor"]',
        'button[data-test="addToCartButton"]',
        'button[data-testid="addToCartButton"]',
        '[data-testid*="add-to-cart"]',
        'button[data-test*="addToCart"]',
        'button[data-test="shipItButton"]',
    ];
    const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const disabledOf = (el) => !!(el.disabled || el.getAttribute('aria-disabled') === 'true');
    let el = null, via = '';
    for (const sel of sels) {
        const cand = document.querySelector(sel);
        if (cand && visible(cand)) { el = cand; via = sel; break; }
    }
    if (!el) {
        const re = /(add to cart|ship it)/i;
        for (const b of document.querySelectorAll('button')) {
            if (visible(b) && re.test(b.textContent || '')) { el = b; via = 'text'; break; }
        }
    }
    const ready = document.readyState;
    if (!el) {
        const body_txt = (document.body && document.body.innerText) || '';
        return {found: false, disabled: true, x: 0, y: 0, w: 0, h: 0, via: '', text: '',
                ready: ready, oos: /out of stock|sold out/i.test(body_txt)};
    }
    try { el.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (e) {}
    const r = el.getBoundingClientRect();
    return {found: true, disabled: disabledOf(el), x: r.left, y: r.top, w: r.width, h: r.height,
            via: via, text: (el.textContent || '').trim().slice(0, 40), ready: ready, oos: false};
})()"""


# 2026-09-16 hot-sku plan P8 (HV-1, TARGET_HARVEST_MISS_PROBE): read-only snapshot
# of a harvest PDP that came back WITHOUT a usable Add-to-cart button. On 09-16
# alt-1 logged 298 "ATC button absent (ready=complete oos=False)" misses and the
# page itself was never recorded, so a HUMAN "Press & Hold" page, a redirect, an
# error page and a buy box that never rendered all looked the same (verdict H-03).
# ONE combined IIFE: the first seven keys duplicate px_challenge.PX_MARKERS_JS
# (same selectors + regexes, so px_challenge.is_px_challenge / describe classify
# it) and the rest describe the page. querySelector/innerText/location only -- no
# events, no clicks, nothing dispatched into the page.
HARVEST_MISS_PROBE_JS = r"""(() => {
  const q = (s) => { try { return !!document.querySelector(s); } catch (e) { return false; } };
  const cnt = (s) => { try { return document.querySelectorAll(s).length; } catch (e) { return -1; } };
  const raw = (document.body && document.body.innerText) || '';
  const txt = raw.slice(0, 20000);
  let path = '';
  try { path = String(location.pathname || ''); } catch (e) { path = ''; }
  let visBtn = 0;
  try {
    for (const b of document.querySelectorAll('button')) {
      const r = b.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) visBtn++;
    }
  } catch (e) { visBtn = -1; }
  const fulfil = cnt('[data-test*="fulfillment" i], [data-testid*="fulfillment" i]');
  const pxContainer = q('#px-captcha, [id^="px-captcha"], [class*="px-captcha"]');
  const pxFilled = (() => {
    try {
      const el = document.querySelector('#px-captcha, [id^="px-captcha"], [class*="px-captcha"]');
      if (!el) return false;
      if (el.querySelector && el.querySelector('iframe')) return true;
      const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
      return !!(r && r.width >= 200 && r.height >= 150);
    } catch (e) { return false; }
  })();
  const pxIframe = q('iframe[src*="px-cdn.net"], iframe[src*="px-cloud.net"], iframe[src*="/captcha/"]');
  const pressHold = /press\s*(&|&amp;|and)\s*hold/i.test(txt);
  const denied = /access to this page has been denied|verify (that )?you are (a )?human|are you a human\??/i.test(txt);
  let hint = 'buybox_without_button';
  if (!raw.trim()) hint = 'blank_body';
  else if (pxContainer || pxIframe || pressHold || denied) hint = 'px_markers';
  else if (!/\/A-\d+/.test(path)) hint = 'not_a_pdp_url';
  else if (/something went wrong|page (was )?not found|can.t find (that|this|the) page|temporarily unavailable/i.test(txt)) hint = 'error_copy';
  else if (/out of stock|sold out|no longer available/i.test(txt)) hint = 'unavailable_copy';
  else if (fulfil === 0) hint = 'no_fulfillment_block';
  return {
    url: String(location.href || ''),
    title: String(document.title || ''),
    px_container: pxContainer,
    px_container_filled: pxFilled,
    px_iframe: pxIframe,
    press_hold: pressHold,
    denied: denied,
    ready: String(document.readyState || ''),
    vis: String(document.visibilityState || ''),
    buttons: cnt('button'),
    buttons_vis: visBtn,
    fulfil: fulfil,
    text: raw.replace(/\s+/g, ' ').trim().slice(0, 160),
    hint: hint
  };
})()"""


def miss_probe_fields(info: Any) -> str:
    """The page half of the `MISS-PROBE` log line from a HARVEST_MISS_PROBE_JS
    result, e.g. "ready=complete vis=visible buttons=41 buttons_vis=12 fulfil=0
    hint=no_fulfillment_block text='...'". Pure; never raises."""
    if not isinstance(info, dict):
        return f"probe_result={type(info).__name__}"

    def _n(k):
        try:
            return int(info.get(k))
        except (TypeError, ValueError):
            return '?'
    text = str(info.get('text') or '')[:160]
    return (f"ready={info.get('ready') or '?'} vis={info.get('vis') or '?'} "
            f"buttons={_n('buttons')} buttons_vis={_n('buttons_vis')} fulfil={_n('fulfil')} "
            f"pxfilled={'yes' if info.get('px_container_filled') else 'no'} "
            f"hint={info.get('hint') or '-'} text={text!r}")


# Runs in-page once per PDP nav (2026-09-09 audit #10): the captured page adds
# were STORE_PICKUP because the PDP defaulted to the profile's store, while the
# shot replays a SHIPPING add. Clicks the Shipping fulfillment cell (a UI
# toggle -- never the Add-to-cart button) when it is present and not selected.
SELECT_SHIPPING_JS = """(() => {
    const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
    const cands = [];
    for (const el of document.querySelectorAll('button, [role="radio"], [role="tab"], label')) {
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        const txt = norm(el.getAttribute('aria-label') || el.textContent).slice(0, 80);
        const dt = norm((el.getAttribute('data-test') || '') + ' ' + (el.getAttribute('data-testid') || ''));
        // NEVER the Add-to-cart / Ship-it BUTTON itself (data-test="shippingButton",
        // "shipItButton", "addToCartButton…"): those are the real add, not a cell.
        if (/button$/.test(dt) || dt.includes('addtocart') || dt.includes('shipit')) continue;
        if (el.tagName === 'BUTTON' && /\\bship it\\b/.test(txt)) continue;
        const isCell = dt.includes('fulfillment') || dt.includes('shipping') || txt.startsWith('shipping');
        if (!isCell) continue;
        if (txt.includes('add to cart') || txt.includes('free shipping') || txt.includes('ship it')) continue;
        const selected = el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-checked') === 'true' ||
                         el.getAttribute('aria-selected') === 'true';
        cands.push({el: el, txt: txt, dt: dt, selected: selected});
    }
    const pick = cands.find(c => c.txt.includes('ship') || c.dt.includes('ship'));
    if (!pick) return {found: false, clicked: false, selected: false, seen: cands.slice(0, 4).map(c => c.txt)};
    if (pick.selected) return {found: true, clicked: false, selected: true, label: pick.txt};
    try { pick.el.click(); } catch (e) { return {found: true, clicked: false, selected: false, error: String(e)}; }
    return {found: true, clicked: true, selected: false, label: pick.txt};
})()"""


def click_point(rect: Dict[str, Any], rng: Optional[random.Random] = None) -> Tuple[float, float]:
    """A jittered point inside the button rect (never the exact centre)."""
    rng = rng or random
    w = float(rect.get("w") or 0.0)
    h = float(rect.get("h") or 0.0)
    x = float(rect.get("x") or 0.0) + w / 2 + rng.uniform(-min(8.0, w * 0.2), min(8.0, w * 0.2))
    y = float(rect.get("y") or 0.0) + h / 2 + rng.uniform(-min(4.0, h * 0.2), min(4.0, h * 0.2))
    return (x, y)


def pdp_url(tcin: str) -> str:
    return f"https://www.target.com/p/-/A-{tcin}"
