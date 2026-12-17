"""
Multi-session pool — persistent Chrome instances per BD IP.

Each session owns:
  - A persistent profile dir (cookies survive across recycles)
  - A dedicated BD proxy IP (via local CONNECT forwarder)
  - A long-lived Chrome browser + tab
  - Its own cookie set, refreshed via tab navigation (not browser relaunch)

Workers dispatch RedSky stock checks via tab.evaluate(fetch(...)) inside the
long-lived tab. The Chrome supplies real JA3/JA4 + accumulated session
trust (live cookies, real visitor_id). The forwarder + per-session profile
isolation makes each session look like a distinct returning Target user.

Lifecycle:
  - start(): launches all sessions staggered over CHROME_STAGGER_TOTAL_S seconds
  - _keepalive_loop: each session re-navigates target.com homepage once per
    refresh_interval_per_session_s (default 1800s = 30 min), round-robin
  - _watchdog_loop: every 30s, recycles any session in state="crashed"
  - stop(): cleanly tears down all browsers and the forwarder pool
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import zendriver as uc
from zendriver import cdp

from src.proxy.local_forwarder import ForwarderPool, parse_bd_proxy_url


# ───────────────────────────────────────────────────────────────────────────
# Zendriver compatibility patch
# ───────────────────────────────────────────────────────────────────────────
# Newer Chrome builds (131+) sometimes omit `sameParty`, `sourceScheme`, and
# `sourcePort` from Network.getAllCookies responses. Zendriver's stock
# `Cookie.from_json` does `json["sameParty"]` (no default) and KeyErrors,
# which causes the response listener to die and the `await tab.send(...)`
# call to hang until timeout. Patch once at import time so every cookie
# fetch in this process is safe.
def _patch_zendriver_cookie_from_json():
    from zendriver.cdp import network as _zdn
    _orig = _zdn.Cookie.from_json
    if getattr(_orig, "_resilient_patched", False):
        return

    def _safe_from_json(cls, json):
        return cls(
            name=str(json["name"]),
            value=str(json["value"]),
            domain=str(json["domain"]),
            path=str(json["path"]),
            size=int(json["size"]),
            http_only=bool(json.get("httpOnly", False)),
            secure=bool(json.get("secure", False)),
            session=bool(json.get("session", False)),
            priority=_zdn.CookiePriority.from_json(json["priority"])
                if "priority" in json else _zdn.CookiePriority("Medium"),
            same_party=bool(json.get("sameParty", False)),
            source_scheme=_zdn.CookieSourceScheme.from_json(json["sourceScheme"])
                if "sourceScheme" in json else _zdn.CookieSourceScheme("Unset"),
            source_port=int(json.get("sourcePort", -1)),
            expires=float(json["expires"]) if json.get("expires") is not None else None,
            same_site=_zdn.CookieSameSite.from_json(json["sameSite"])
                if json.get("sameSite") is not None else None,
            partition_key=_zdn.CookiePartitionKey.from_json(json["partitionKey"])
                if json.get("partitionKey") is not None else None,
            partition_key_opaque=bool(json["partitionKeyOpaque"])
                if json.get("partitionKeyOpaque") is not None else None,
        )
    _safe_from_json._resilient_patched = True
    _zdn.Cookie.from_json = classmethod(_safe_from_json)

_patch_zendriver_cookie_from_json()


def _patch_zendriver_client_security_state():
    """Chrome 148+ renamed `privateNetworkRequestPolicy` →
    `localNetworkAccessRequestPolicy` in the ClientSecurityState CDP payload.
    Older zendriver builds (which we're pinned to) unconditionally access the
    old key and KeyError on every Network.requestWillBeSentExtraInfo event —
    the listener_loop catches it but logs each one at INFO with a full
    traceback, flooding 8h-run logs.

    Inject the renamed field from the new one (or a sensible default) before
    delegating, eliminating the spam at the source.
    """
    from zendriver.cdp import network as _zdn
    _orig = _zdn.ClientSecurityState.from_json
    if getattr(_orig, "_resilient_patched", False):
        return

    def _safe_from_json(cls, json):
        if "privateNetworkRequestPolicy" not in json:
            json = {**json,
                    "privateNetworkRequestPolicy":
                        json.get("localNetworkAccessRequestPolicy", "Allow")}
        return _orig.__func__(cls, json)

    _safe_from_json._resilient_patched = True
    _zdn.ClientSecurityState.from_json = classmethod(_safe_from_json)


_patch_zendriver_client_security_state()

logger = logging.getLogger(__name__)

# Module-level registry of every Chrome PID this pool has launched. The pool
# runs inside a daemon thread; on Ctrl+C app.py's shutdown handler ends in
# os._exit(), which skips daemon-thread finalizers — so the async stop()/
# _teardown_browser() path that would normally close these Chromes never runs
# and the N monitoring browsers leak (observed via run_bot_with_nightly_restart).
# This registry lets the synchronous shutdown path reap them by PID. Populated
# at launch, pruned on teardown.
_POOL_CHROME_PIDS: set[int] = set()


def kill_all_pool_chromes():
    """Synchronously hard-kill every Chrome process tree this pool launched.
    Safe to call from a signal handler / atexit (no event loop needed), which
    is the whole point — the async teardown never runs under os._exit()."""
    pids = list(_POOL_CHROME_PIDS)
    if not pids:
        return
    for pid in pids:
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               capture_output=True, timeout=5)
            else:
                import signal as _signal
                os.killpg(os.getpgid(pid), _signal.SIGKILL)
        except Exception as e:
            logger.warning(f"[MULTI_SESSION] pool chrome kill failed pid={pid}: {e}")
        finally:
            _POOL_CHROME_PIDS.discard(pid)
    logger.info(f"[MULTI_SESSION] killed {len(pids)} pool Chrome process tree(s) on shutdown")


HARVESTER_RELEVANT_COOKIES = {
    "visitorId", "_px2", "_px3", "_pxvid", "_pxhd", "pxcts",
    "_abck", "bm_sz", "bm_sv", "bm_so", "bm_ni",
    "TealeafAkaSid", "3YCzT93n",
    "_tgt_session", "sapphire", "ffsession",
    "UserLocation", "fiatsCookie", "crl8.fpcuid",
}

DEFAULT_REFRESH_INTERVAL_PER_SESSION_S = 1800     # each session keepalive every 30 min
SETTLE_AFTER_NAV_S = 8
# After the homepage nav, poll for the Target cookie set every
# COOKIE_HARVEST_POLL_S up to COOKIE_HARVEST_TIMEOUT_S before giving up — a
# slow BD proxy can take well past SETTLE_AFTER_NAV_S to finish writing the
# Shape/Akamai cookies, and a single fixed-delay harvest then catches nothing.
COOKIE_HARVEST_POLL_S = 3
COOKIE_HARVEST_TIMEOUT_S = 30
HOMEPAGE_URL = "https://www.target.com"
DEFAULT_FORWARDER_BASE_PORT = 22000

# Stagger window for initial 22-Chrome launch — prevents Shape from seeing
# 22 fresh sessions appear in a coordinated burst.
DEFAULT_STAGGER_TOTAL_S = 600          # 10 min spread (envvar CHROME_STAGGER_TOTAL_S overrides)

# Watchdog runs every WATCHDOG_INTERVAL_S; recycles at most one session per tick.
WATCHDOG_INTERVAL_S = 30
RECYCLE_COOLDOWN_S = 60                # min time between recycle attempts per session

# When this many consecutive errors hit a session in TabDispatcher, the
# dispatcher flips s.state="crashed" so the watchdog will recycle it.
# Raised 5 -> 10 (Fix #4, post-5/21 incident): at 5, a transient pool-wide
# blip (e.g. a brief Shape hiccup or network stall) cascade-recycles many
# sessions at once, amplifying the outage. 10 absorbs short blips while
# still catching genuinely dead sessions.
CONSECUTIVE_ERROR_RECYCLE_THRESHOLD = 10

# Fix #5 (post-5/21): subnet-aware session pick. Each session timestamps its
# recent 4xx (Shape block/throttle-class) responses; pick_session sums them
# per /16 and skips any /16 with >= SUBNET_4XX_EXCLUDE_THRESHOLD inside the
# trailing RECENT_4XX_WINDOW_S, draining a souring subnet before it cascades.
RECENT_4XX_WINDOW_S = 300
SUBNET_4XX_EXCLUDE_THRESHOLD = 2

# Fix #6 (post-5/21): Windows orphan-Chrome cleanup. After this many
# consecutive launch failures, kill leftover chrome.exe pinned to this
# session's profile dir; after the larger count, also rotate the (likely
# corrupt) profile dir.
ORPHAN_KILL_AFTER_FAILURES = 5
PROFILE_ROTATE_AFTER_FAILURES = 10


def _pinned_ip(url: str) -> str:
    m = re.search(r"-ip-([\d\.]+):", url)
    return m.group(1) if m else ""


def _subnet_16(ip: str) -> str:
    """First two octets of an IPv4 — the /16 a BD ISP IP shares with its
    neighbors. BD allocates ISP IPs in /16 blocks, so Shape reputation hits
    tend to cluster by /16."""
    parts = ip.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else ip


@dataclass
class SessionEntry:
    id: str
    proxy_url: str
    proxy_ip: str
    local_port: int
    profile_dir: Path
    visitor_id: str = ""
    cookies: dict[str, str] = field(default_factory=dict)
    harvested_at: float = 0.0
    last_refresh_attempt: float = 0.0
    failed_refreshes: int = 0
    # ── persistent-mode fields ──
    browser: Any = None                  # uc.Browser, kept alive across requests
    chrome_pid: Optional[int] = None     # OS PID of this session's Chrome (for shutdown reap)
    tab: Any = None                      # long-lived target.com tab on this Chrome
    busy_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    in_flight: bool = False              # cheap non-blocking check before pick
    last_request_at: float = 0.0
    last_homepage_nav_at: float = 0.0
    consecutive_errors: int = 0
    crash_count: int = 0
    consecutive_launch_failures: int = 0  # Fix #6: drives orphan-kill / profile rotate
    recent_4xx: deque = field(default_factory=deque)  # Fix #5: recent 4xx timestamps
    state: str = "starting"              # starting | ready | refreshing | crashed | recycling
    # 2026-09-07 per-session HUMAN/PerimeterX captcha park. The resilient checker
    # sets it on a RedSky captcha 403 from THIS Chrome; pick_session skips the
    # session until it expires (the wall is IP-range reputation — the same fresh
    # profile read 200 on 72.56.x while 31.105.x / 168.158.x were walled).
    captcha_parked_until: float = 0.0
    captcha_hits: int = 0
    # 2026-09-09 app-channel (apps_raw) per-IP rate limiter: at 2 reads/s one exit
    # flipped to HTTP 404 on every read after ~174 reads (~90 s), no captcha; at
    # 0.5/s it read 293/293 for 10 min. A short per-session park, separate from
    # the captcha ladder and from the /16 souring logic (a rate limit is per IP).
    rate_parked_until: float = 0.0
    rate_parks: int = 0
    raw_ok_seen: bool = False            # this session has read HTTP 200 on the app channel

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "proxy_ip": self.proxy_ip,
            "visitor_id": self.visitor_id,
            "cookies": self.cookies,
            "harvested_at": self.harvested_at,
            "state": self.state,
            "crash_count": self.crash_count,
        }


class MultiSessionPool:
    """
    Maintains N permanently-running Chrome instances for the TabDispatcher
    to fire stock checks against. Each Chrome stays up across all requests;
    a keepalive loop refreshes session cookies by re-navigating the existing
    tab back to target.com on a schedule (no browser restart).

    A watchdog recycles individual Chromes that crash (one at a time, with a
    cooldown) without disturbing the rest of the pool.
    """

    def __init__(
        self,
        proxy_urls: list[str],
        cookies_jar_path: Path = Path("state/cookies_jar.json"),
        profile_root: Path = Path("state/session_profiles"),
        forwarder_base_port: int = DEFAULT_FORWARDER_BASE_PORT,
        refresh_interval_per_session_s: float = DEFAULT_REFRESH_INTERVAL_PER_SESSION_S,
        harvest_via_local_ip: bool = False,
    ):
        # If harvest_via_local_ip=True, Chromes launch WITHOUT --proxy-server,
        # so the cookie harvest happens on the user's home IP (high trust).
        # Workers would still need to send requests through BD — but in the
        # persistent-Chrome architecture, the worker IS the Chrome, so this
        # flag effectively makes the entire session use the home IP. Only
        # useful if you have ≤10 sessions and want to bypass BD entirely.
        self.proxy_urls = list(proxy_urls)
        self.harvest_via_local_ip = harvest_via_local_ip
        self.cookies_jar_path = Path(cookies_jar_path)
        self.cookies_jar_path.parent.mkdir(parents=True, exist_ok=True)
        self.profile_root = Path(profile_root)
        self.profile_root.mkdir(parents=True, exist_ok=True)
        self.refresh_interval_per_session_s = refresh_interval_per_session_s

        self.sessions: list[SessionEntry] = []
        self.forwarder_pool = ForwarderPool()
        for i, url in enumerate(self.proxy_urls):
            port = forwarder_base_port + i
            up = self.forwarder_pool.add_upstream(url, port)
            session_id = f"s{i+1}"
            profile_dir = self.profile_root / session_id
            profile_dir.mkdir(parents=True, exist_ok=True)
            self.sessions.append(SessionEntry(
                id=session_id,
                proxy_url=url,
                proxy_ip=up.pinned_ip,
                local_port=port,
                profile_dir=profile_dir,
            ))

        self._stop_event = asyncio.Event()
        self._keepalive_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._launch_task: Optional[asyncio.Task] = None

    # ───────── lifecycle ─────────

    async def start(self):
        await self.forwarder_pool.start_all()
        # Block here until ALL Chromes are launched. Mixing ongoing launches
        # with in-progress purchases creates contention (the user observed:
        # 1st purchase fired fine, but the subsequent stream of new-Chrome
        # launches blocked the test-mode purchase loop from re-firing). Wait
        # for the full pool to be ready, then let the dispatcher take over.
        # With CHROME_STAGGER_TOTAL_S=30 the wait is ~30s, not 10min.
        await self._launch_all_persistent()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop(),
                                                   name="multi_session_keepalive")
        self._watchdog_task = asyncio.create_task(self._watchdog_loop(),
                                                  name="multi_session_watchdog")
        ready, total = self.session_count()
        logger.info(f"[MULTI_SESSION] started — {ready}/{total} sessions ready, "
                    f"dispatcher cleared to begin sweeping")

    async def stop(self):
        """Tear down with hard time bounds at every step. Without these, a
        zendriver browser.stop() that hangs on a CDP socket OR a forwarder
        server.wait_closed() blocked on an open CONNECT tunnel keeps the bot
        from exiting on Ctrl+C (observed during 60-min stress 2026-05-13)."""
        self._stop_event.set()
        for t in (self._launch_task, self._keepalive_task, self._watchdog_task):
            if t:
                t.cancel()
                try:
                    await asyncio.wait_for(t, timeout=2.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
        # Tear down browsers in parallel — sequential 5s timeouts × N sessions
        # adds up to N×5s worst case. Parallel = max 5s for the whole pool.
        try:
            await asyncio.wait_for(
                asyncio.gather(*(self._teardown_browser(s) for s in self.sessions),
                               return_exceptions=True),
                timeout=8.0,
            )
        except asyncio.TimeoutError:
            logger.warning("[MULTI_SESSION] browser teardown timed out — "
                           "leaving Chrome processes for OS to reap")
        try:
            await asyncio.wait_for(self.forwarder_pool.stop_all(), timeout=6.0)
        except (asyncio.TimeoutError, Exception):
            pass
        logger.info("[MULTI_SESSION] stopped")

    # ───────── launch ─────────

    async def _launch_all_persistent(self):
        """Launch every session sequentially, staggered over CHROME_STAGGER_TOTAL_S
        seconds with per-launch jitter. Shape sees Chromes appearing as if real
        users opened Target at independent random moments — not a coordinated
        bot army flashing into existence."""
        stagger_total = float(os.environ.get("CHROME_STAGGER_TOTAL_S",
                                             str(DEFAULT_STAGGER_TOTAL_S)))
        n = max(1, len(self.sessions))
        per_session_gap = stagger_total / n
        logger.info(f"[MULTI_SESSION] launching {n} persistent Chromes "
                    f"(stagger={stagger_total:.0f}s, gap≈{per_session_gap:.1f}s/session)")
        for i, s in enumerate(self.sessions):
            await self._launch_persistent_one(s)
            self._write_jar()
            if i < len(self.sessions) - 1:
                gap = per_session_gap * random.uniform(0.7, 1.3)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=gap)
                    return
                except asyncio.TimeoutError:
                    pass

    def _wipe_profile(self, s: SessionEntry) -> None:
        """Delete + recreate one pool session's scratch profile dir (guarded to
        profile_root). Used by RESILIENT_POOL_FRESH_PROFILES=1 (2026-09-07)."""
        try:
            pd = Path(s.profile_dir).resolve()
            root = Path(self.profile_root).resolve()
            if root not in pd.parents:
                logger.warning(f"[MULTI_SESSION] {s.id}: refusing to wipe {pd} (outside {root})")
                return
            if pd.exists():
                shutil.rmtree(pd, ignore_errors=True)
            pd.mkdir(parents=True, exist_ok=True)
            s.cookies = {}
            s.visitor_id = ""
            logger.info(f"[MULTI_SESSION] {s.id}: fresh profile "
                        f"(RESILIENT_POOL_FRESH_PROFILES=1) at {pd}")
        except Exception as e:
            logger.warning(f"[MULTI_SESSION] {s.id}: profile wipe failed ({e}) — launching as-is")

    async def _launch_persistent_one(self, s: SessionEntry):
        """Launch this session's Chrome and park its tab open on target.com.
        Does NOT close the browser. Records cookies and visitor_id, sets
        s.state='ready' on success or 'crashed' on failure."""
        s.state = "starting"
        s.last_refresh_attempt = time.time()
        # 2026-09-07: RESILIENT_POOL_FRESH_PROFILES=1 wipes this session's scratch
        # profile before launch so the Chrome mints fresh HUMAN/PerimeterX ids
        # (_pxvid/_pxhd) instead of re-presenting the ones flagged on 09-04. The
        # pool profiles hold nothing but Target cookies re-harvested on every
        # launch; never applied outside profile_root. Default OFF (=exact prior).
        if os.environ.get("RESILIENT_POOL_FRESH_PROFILES", "0") == "1":
            self._wipe_profile(s)
        browser_args = [
            "--window-size=1024,768",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-sync",
            "--no-experiments",
            "--metrics-recording-only",
            # BD ISP proxies hard-block google.com — every Chrome→Google call
            # returns 403 in BD's logs and obscures real Target traffic. These
            # flags suppress the remaining Google chatter not covered by
            # --disable-background-networking (safebrowsing, optimization-hints,
            # translate, media-router, account-consistency, domain-reliability).
            "--safebrowsing-disable-auto-update",
            "--disable-client-side-phishing-detection",
            "--disable-domain-reliability",
            # Chrome honors only the LAST --disable-features flag, so we
            # include zendriver's IsolateOrigins/site-per-process here too —
            # otherwise this overwrites the site-isolation disable.
            "--disable-features=IsolateOrigins,site-per-process,"
            "OptimizationHints,Translate,MediaRouter,DialMediaRouteProvider,"
            "InterestFeedV2,CalculateNativeWinOcclusion,AccountConsistency,"
            "SafeBrowsingEnhancedProtectionMessageInInterstitials",
        ]
        # 2026-09-09 focus-steal fix. These 16 sweep Chromes launching at boot are
        # the bulk of the windows that steal foreground from a fullscreen game.
        # They are read-only stock monitors — they never need to be seen or
        # hand-solved (unlike the account browsers, which stay on-screen for the
        # Press & Hold hand-solve). Shove them off-screen. CDP/screenshots are
        # unaffected by window position. Windows only. Kill: TARGET_LAUNCH_OFFSCREEN=0.
        if (sys.platform == "win32"
                and os.environ.get("TARGET_LAUNCH_OFFSCREEN", "1").strip().lower()
                not in ("0", "false", "no", "off")):
            browser_args.append("--window-position=-32000,-32000")
        if not self.harvest_via_local_ip:
            browser_args.insert(0, f"--proxy-server=127.0.0.1:{s.local_port}")
        cfg = uc.Config(
            user_data_dir=str(s.profile_dir.resolve()),
            headless=False,
            sandbox=sys.platform != "darwin",
            browser_args=browser_args,
            browser_connection_timeout=1.0,
            browser_connection_max_tries=30,
        )
        try:
            t0 = time.time()
            s.browser = await uc.start(cfg)
            # Track the Chrome PID so the synchronous shutdown path can reap it
            # even when os._exit() skips the async teardown (see kill_all_pool_chromes).
            s.chrome_pid = getattr(s.browser, "_process_pid", None)
            if s.chrome_pid:
                _POOL_CHROME_PIDS.add(s.chrome_pid)
            s.tab = await asyncio.wait_for(s.browser.get(HOMEPAGE_URL), timeout=30.0)
            # Poll for the Target cookie set rather than trusting one fixed
            # settle — a slow proxy can take past SETTLE_AFTER_NAV_S before
            # Shape/Akamai finish writing _abck/bm_sz/visitorId.
            await self._await_session_cookies(s)
            if not s.cookies or not s.visitor_id:
                # "ready" with no usable cookies is dead weight — pick_session
                # skips it forever. Treat as a failed launch so the watchdog
                # recycles it (and Fix #6 escalates if it keeps failing).
                raise RuntimeError(
                    f"homepage nav harvested no usable cookies "
                    f"(cookies={len(s.cookies)}, visitor_id={'set' if s.visitor_id else 'missing'})")
            s.last_homepage_nav_at = time.time()
            s.state = "ready"
            s.consecutive_errors = 0
            s.consecutive_launch_failures = 0
            logger.info(f"[MULTI_SESSION] {s.id} ({s.proxy_ip}) ready "
                        f"cookies={len(s.cookies)} visitor_id={s.visitor_id[:8]}... "
                        f"({time.time()-t0:.1f}s)")
        except Exception as e:
            logger.warning(f"[MULTI_SESSION] {s.id} launch failed: {e}")
            await self._teardown_browser(s)
            s.state = "crashed"
            s.crash_count += 1
            s.consecutive_launch_failures += 1
            # Fix #6: a stuck prior Chrome holding the profile's SingletonLock
            # makes every relaunch fail; escalate cleanup as failures pile up.
            if (sys.platform == "win32"
                    and s.consecutive_launch_failures >= ORPHAN_KILL_AFTER_FAILURES):
                await self._kill_orphan_chromes_for(s)
            if s.consecutive_launch_failures >= PROFILE_ROTATE_AFTER_FAILURES:
                self._rotate_profile_dir(s)

    async def _refresh_cookies_from_tab(self, s: SessionEntry):
        """Pull current cookies off the existing tab (no nav). Caller is
        expected to have just navigated the tab if cookie refresh is the goal."""
        if s.tab is None:
            return
        response = await asyncio.wait_for(
            s.tab.send(cdp.network.get_all_cookies()), timeout=5.0
        )
        new_cookies = {c.name: c.value for c in response
                       if c.name in HARVESTER_RELEVANT_COOKIES}
        if new_cookies:
            s.cookies = new_cookies
            s.visitor_id = new_cookies.get("visitorId", s.visitor_id)
            s.harvested_at = time.time()

    async def _await_session_cookies(self, s: SessionEntry):
        """Poll the freshly-navigated tab for the Target cookie set. A slow BD
        proxy can take past SETTLE_AFTER_NAV_S before Shape/Akamai finish
        writing _abck/bm_sz/visitorId; a single fixed-delay harvest then
        catches nothing and the session goes "ready" but unpickable
        (observed repeatedly on 31.105.153.101). Returns as soon as a usable
        cookie set is present, or after COOKIE_HARVEST_TIMEOUT_S — the caller
        treats a still-empty result as a failed launch."""
        await asyncio.sleep(SETTLE_AFTER_NAV_S)
        deadline = time.time() + COOKIE_HARVEST_TIMEOUT_S
        while True:
            try:
                await self._refresh_cookies_from_tab(s)
            except Exception as e:
                logger.debug(f"[MULTI_SESSION] {s.id} cookie harvest poll: {e}")
            if (s.cookies and s.visitor_id) or time.time() >= deadline:
                return
            await asyncio.sleep(COOKIE_HARVEST_POLL_S)

    # ───────── keepalive ─────────

    async def _keepalive_loop(self):
        """Round-robin: each session re-navigates target.com once per
        refresh_interval_per_session_s. With 22 sessions and 1800s interval,
        gap is ~82s between heartbeats — never bursty, always one Chrome
        active at a time."""
        per_session = self.refresh_interval_per_session_s
        gap = per_session / max(1, len(self.sessions))
        while not self._stop_event.is_set():
            for s in self.sessions:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=gap)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    await self._heartbeat_one(s)
                except Exception as e:
                    logger.warning(f"[MULTI_SESSION] {s.id} heartbeat failed: {e}")
                    s.failed_refreshes += 1

    async def _heartbeat_one(self, s: SessionEntry):
        """Navigate this session's EXISTING tab back to target.com homepage,
        let cookies settle, dump them. Browser stays alive throughout."""
        if s.state != "ready" or s.tab is None:
            return
        async with s.busy_lock:
            s.state = "refreshing"
            try:
                await asyncio.wait_for(s.tab.get(HOMEPAGE_URL), timeout=20.0)
                await asyncio.sleep(random.uniform(4.0, 8.0))
                await self._refresh_cookies_from_tab(s)
                s.last_homepage_nav_at = time.time()
                s.state = "ready"
                self._write_jar()
                logger.debug(f"[MULTI_SESSION] {s.id} heartbeat ok "
                             f"cookies={len(s.cookies)}")
            except Exception:
                s.state = "crashed"
                s.consecutive_errors += 1
                raise

    # ───────── crash recovery ─────────

    async def _watchdog_loop(self):
        """Every WATCHDOG_INTERVAL_S, look for sessions in state='crashed' that
        haven't been retried in RECYCLE_COOLDOWN_S, recycle ONE per tick (so
        we don't burst-relaunch the entire pool if everything failed at once)."""
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(),
                                       timeout=WATCHDOG_INTERVAL_S)
                return
            except asyncio.TimeoutError:
                pass
            now = time.time()
            for s in self.sessions:
                if s.state == "crashed" and (now - s.last_refresh_attempt) > RECYCLE_COOLDOWN_S:
                    asyncio.create_task(self._recycle_one(s),
                                        name=f"recycle_{s.id}")
                    break    # one recycle per tick

    async def _recycle_one(self, s: SessionEntry):
        """Tear down a crashed session and relaunch it. Profile dir is
        preserved so cookies survive the recycle."""
        if s.state == "recycling":
            return
        prior_state = s.state
        s.state = "recycling"
        logger.info(f"[MULTI_SESSION] recycling {s.id} (was={prior_state}, "
                    f"crash_count={s.crash_count})")
        await self._teardown_browser(s)
        await asyncio.sleep(random.uniform(5, 15))
        await self._launch_persistent_one(s)

    async def _teardown_browser(self, s: SessionEntry):
        if s.browser is not None:
            try:
                await asyncio.wait_for(s.browser.stop(), timeout=5.0)
            except Exception:
                pass
            s.browser = None
        if s.chrome_pid:
            _POOL_CHROME_PIDS.discard(s.chrome_pid)
            s.chrome_pid = None
        s.tab = None

    async def _kill_orphan_chromes_for(self, s: SessionEntry):
        """Windows-only (Fix #6): kill any leftover chrome.exe still pinned to
        this session's profile dir. Repeated launch failures usually mean a
        prior Chrome didn't die and is holding the profile's SingletonLock, so
        every relaunch fails. Scoped to this session's profile path — never
        touches the other pool Chromes or the user's own browser. The regex
        boundary stops profile 's1' from also matching 's10'..'s16'."""
        if sys.platform != "win32":
            return
        profile = str(s.profile_dir.resolve())
        ps = (
            f"$p='{profile}'; "
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            "Where-Object { $_.CommandLine -match "
            "([regex]::Escape($p) + '($|\\s|\")') } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                timeout=15, capture_output=True,
            )
            logger.warning(f"[MULTI_SESSION] {s.id} killed orphan chrome.exe "
                            f"holding profile {s.profile_dir.name} "
                            f"(after {s.consecutive_launch_failures} launch failures)")
        except Exception as e:
            logger.warning(f"[MULTI_SESSION] {s.id} orphan-kill failed: {e}")

    def _rotate_profile_dir(self, s: SessionEntry):
        """Fix #6: after PROFILE_ROTATE_AFTER_FAILURES consecutive launch
        failures the profile dir itself is the prime suspect (corrupt
        SingletonLock, broken prefs, half-written cookie DB). Move it aside
        and start fresh — cookies are re-harvestable on the next launch."""
        old = s.profile_dir
        try:
            if old.exists():
                bak = old.with_name(f"{old.name}.corrupt.{int(time.time())}")
                old.rename(bak)
                logger.warning(f"[MULTI_SESSION] {s.id} rotated corrupt profile "
                               f"dir -> {bak.name}")
        except OSError as e:
            logger.warning(f"[MULTI_SESSION] {s.id} profile rename failed ({e}); "
                           f"wiping in place")
            shutil.rmtree(old, ignore_errors=True)
        try:
            s.profile_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"[MULTI_SESSION] {s.id} profile recreate failed: {e}")

    # ───────── persistence ─────────

    def _write_jar(self):
        """Snapshot current cookies + visitor_ids to disk for forensic / restart
        purposes. The on-disk file is NOT load-bearing: live state is in the
        Chrome processes. Atomic write + fsync for power-loss safety."""
        payload = {
            "schema": "multi_session_v2_persistent",
            "sessions": [s.to_dict() for s in self.sessions if s.cookies],
            "updated_at": time.time(),
        }
        tmp = self.cookies_jar_path.with_suffix(f".tmp.{os.getpid()}")
        try:
            data = json.dumps(payload, indent=2)
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp, self.cookies_jar_path)
        except Exception as e:
            logger.warning(f"[MULTI_SESSION] jar write failed: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass

    # ───────── worker-facing API ─────────

    def raw_decoupled(self) -> bool:
        """2026-12-16 FX-1216-DECOUPLE (RESILIENT_RAW_DECOUPLED=1, default 0).
        True when stock reads need nothing from the pool Chromes: the apps_raw
        channel is a plain urllib GET with fixed app headers, and
        harvest_via_local_ip sends it direct from the home IP (no forwarder).
        The sweep then must not stop because a scratch Chrome is refreshing or
        crashed: with a single session every 30-min heartbeat blinded it 3-8 s
        (36 of 36 on run_20261118_002152). Captcha / rate parks still apply."""
        if os.environ.get("RESILIENT_RAW_DECOUPLED", "0").strip() != "1":
            return False
        if not getattr(self, "harvest_via_local_ip", False):
            return False
        from src.monitoring import redsky_channel as _rc
        return _rc.is_raw()

    def pick_session(self) -> Optional[SessionEntry]:
        """Pick a random ready, non-busy session, biased away from souring
        subnets. None if no session is available (all parked / busy /
        refreshing / crashed).

        Fix #5: any /16 with >= SUBNET_4XX_EXCLUDE_THRESHOLD 4xx responses in
        the trailing RECENT_4XX_WINDOW_S is excluded from the pick, so a
        subnet under Shape pressure is drained before it drags the pool down.
        If excluding souring subnets would leave nothing, fall back to the
        full ready set — availability beats avoidance."""
        now = time.time()
        if self.raw_decoupled():
            # One home IP: a park on any session is a park of the IP, and one
            # read at a time, so N sessions can never multiply the request rate.
            if not self.usable_session_count(now) or any(s.in_flight for s in self.sessions):
                return None
            return self.sessions[0]
        ready = [s for s in self.sessions
                 if s.state == "ready"
                 and s.tab is not None
                 and not s.in_flight
                 and s.cookies
                 and s.visitor_id
                 and s.captcha_parked_until <= now    # 2026-09-07 per-session captcha park
                 and s.rate_parked_until <= now]      # 2026-09-09 apps_raw 404 rate park
        if not ready:
            return None
        # Tally recent 4xx per /16, pruning each session's window in place.
        subnet_4xx: dict[str, int] = {}
        for s in self.sessions:
            if not s.recent_4xx:
                continue
            fresh = deque(t for t in s.recent_4xx
                          if now - t <= RECENT_4XX_WINDOW_S)
            if len(fresh) != len(s.recent_4xx):
                s.recent_4xx = fresh
            if fresh:
                net = _subnet_16(s.proxy_ip)
                subnet_4xx[net] = subnet_4xx.get(net, 0) + len(fresh)
        healthy = [s for s in ready
                   if subnet_4xx.get(_subnet_16(s.proxy_ip), 0)
                   < SUBNET_4XX_EXCLUDE_THRESHOLD]
        if healthy and len(healthy) < len(ready):
            soured = sorted(n for n, c in subnet_4xx.items()
                            if c >= SUBNET_4XX_EXCLUDE_THRESHOLD)
            logger.debug(f"[MULTI_SESSION] pick_session steering away from "
                         f"souring /16s {soured} "
                         f"({len(ready) - len(healthy)} session(s) excluded)")
            # 2026-10-06 RESILIENT_SUBNET_STEER_LOG=1 (log-only): the same fact at
            # INFO, at most once a minute -- on 10-06 the four
            # 168.158/16 exits got ~20% fewer reads and the cause was invisible.
            try:
                if os.environ.get('RESILIENT_SUBNET_STEER_LOG', '0').strip() == '1':
                    if now - float(getattr(self, '_steer_log_ts', 0.0) or 0.0) >= 60.0:
                        self._steer_log_ts = now
                        logger.info(f"[MULTI_SESSION] pick_session steering away from souring /16s "
                                    f"{soured} ({len(ready) - len(healthy)} of {len(ready)} ready "
                                    f"session(s) excluded; >= {SUBNET_4XX_EXCLUDE_THRESHOLD} 4xx "
                                    f"in {RECENT_4XX_WINDOW_S:.0f}s)")
            except Exception:
                pass
        return random.choice(healthy if healthy else ready)

    def session_count(self) -> tuple[int, int]:
        """Return (ready_sessions, total_sessions)."""
        ready = sum(1 for s in self.sessions
                    if s.state == "ready" and s.cookies and s.visitor_id)
        return ready, len(self.sessions)

    def usable_session_count(self, now: Optional[float] = None) -> int:
        """2026-09-07: ready sessions that are NOT captcha-parked — the number
        the sweep-rate cap (RESILIENT_PER_IP_MAX_RPS) is multiplied by."""
        t = time.time() if now is None else now
        if self.raw_decoupled():
            # All sessions share the one home IP, so they count as ONE.
            return int(bool(self.sessions) and all(
                s.captcha_parked_until <= t and s.rate_parked_until <= t
                for s in self.sessions))
        return sum(1 for s in self.sessions
                   if s.state == "ready" and s.cookies and s.visitor_id
                   and s.captcha_parked_until <= t
                   and s.rate_parked_until <= t)

    def captcha_parked_count(self, now: Optional[float] = None) -> int:
        t = time.time() if now is None else now
        return sum(1 for s in self.sessions if s.captcha_parked_until > t)

    def state_summary(self) -> dict[str, int]:
        out = {"starting": 0, "ready": 0, "refreshing": 0,
               "crashed": 0, "recycling": 0}
        for s in self.sessions:
            out[s.state] = out.get(s.state, 0) + 1
        return out
