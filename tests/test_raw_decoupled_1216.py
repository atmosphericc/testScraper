#!/usr/bin/env python3
"""2026-12-16 FX-1216-DECOUPLE: with RESILIENT_RAW_DECOUPLED=1 the home-IP raw stock
read keeps running while the pool Chrome refreshes or is crashed. Flag off = prior
behaviour. The rate cap, parks and one-read-at-a-time still hold.
Stubbed HTTP only: no browser, no network.

Run: python tests/test_raw_decoupled_1216.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.monitoring.stock_check_resilient import effective_sweep_rate          # noqa: E402
from src.monitoring.tab_dispatcher import (                                   # noqa: E402
    CONSECUTIVE_ERROR_RECYCLE_THRESHOLD, TabDispatcher)
from src.session.multi_session_pool import MultiSessionPool, SessionEntry      # noqa: E402

PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    PASS += bool(cond)
    FAIL += (not cond)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}")


def env(flag="1", channel="apps_raw"):
    os.environ["RESILIENT_RAW_DECOUPLED"] = flag
    os.environ["RESILIENT_REDSKY_CHANNEL"] = channel


def make(n=1, state="ready", local=True):
    pool = MultiSessionPool.__new__(MultiSessionPool)
    pool.harvest_via_local_ip = local
    pool.sessions = []
    for i in range(1, n + 1):
        s = SessionEntry(id=f"s{i}", proxy_url="http://u:p@h:1", proxy_ip=f"10.0.{i}.1",
                         local_port=22000 + i, profile_dir=Path("state/x") / f"s{i}")
        s.state, s.tab, s.cookies, s.visitor_id = state, object(), {"visitorId": "X"}, "X"
        pool.sessions.append(s)
    return pool


class Http:
    """Stands in for the blocking urllib GET; records calls and the proxy used."""
    def __init__(self, reply=(200, '{"data": {}}'), delay=0.0):
        self.reply, self.delay, self.proxies = reply, delay, []

    def __call__(self, url, headers, proxy, timeout_s):
        self.proxies.append(proxy)
        time.sleep(self.delay)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def dispatcher(pool, http):
    d = TabDispatcher(session_pool=pool, tcins=["1010892076"], store_id="1234")
    d._raw_apps_get = http
    return d


async def sweep_during_heartbeat(pool, http):
    s = pool.sessions[0]
    async with s.busy_lock:                 # what _heartbeat_one holds for 4-28 s
        s.state = "refreshing"
        try:
            return await asyncio.wait_for(dispatcher(pool, http).dispatch_one_sweep(), 1.5)
        except asyncio.TimeoutError:
            return "blocked"


async def main():
    for st in ("refreshing", "crashed", "recycling", "starting"):
        env("1")
        check(f"on_{st}_still_usable", make(state=st).usable_session_count() == 1)
        env("0")
        p = make(state=st)
        check(f"off_{st}_not_usable", p.usable_session_count() == 0 and p.pick_session() is None)

    env("1")
    h = Http()
    r = await sweep_during_heartbeat(make(), h)
    check("on_read_lands_during_heartbeat", getattr(r, "http_status", 0) == 200 and len(h.proxies) == 1)
    check("on_read_is_direct", h.proxies == [None])
    env("0")
    h = Http()
    r = await sweep_during_heartbeat(make(), h)
    check("off_no_read_during_heartbeat", r is None and not h.proxies)

    env("1")
    p = make(state="crashed")
    p.sessions[0].tab, p.sessions[0].cookies = None, {}
    h = Http()
    r = await dispatcher(p, h).dispatch_one_sweep()
    check("on_reads_without_any_chrome", r.http_status == 200)

    # Only in the mode where the read really is Chrome-free and proxy-free.
    env("1")
    check("inert_with_proxies", make(state="crashed", local=False).usable_session_count() == 0)
    env("1", "web")
    check("inert_on_web_channel", make(state="crashed").usable_session_count() == 0)

    # Request rate must not grow: one IP whatever the session count.
    env("1")
    check("ten_sessions_count_once", make(10).usable_session_count() == 1)
    check("rate_stays_half", effective_sweep_rate(3.0, make(10).usable_session_count(), 0.5) == 0.5)
    p = make(2)
    h = Http(delay=0.3)
    d = dispatcher(p, h)
    rs = await asyncio.gather(d.dispatch_one_sweep(), d.dispatch_one_sweep())
    check("one_read_at_a_time", len(h.proxies) == 1 and rs.count(None) == 1)

    # Parks still stop the reads.
    for field in ("captcha_parked_until", "rate_parked_until"):
        p = make(2)
        setattr(p.sessions[1], field, time.time() + 600)
        check(f"{field}_stops_reads", p.usable_session_count() == 0 and p.pick_session() is None)
        setattr(p.sessions[1], field, time.time() - 1)
        check(f"{field}_expires", p.usable_session_count() == 1 and p.pick_session() is not None)
    p = make()
    h = Http()
    d = dispatcher(p, h)
    await d.dispatch_one_sweep()
    h.reply = (404, '{"errors":[{"message":"Not Found"}],"data":{}}')
    await d.dispatch_one_sweep()
    check("rate_limit_404_parks_the_ip", await d.dispatch_one_sweep() is None and len(h.proxies) == 2)

    # Failed reads no longer restart a Chrome that had nothing to do with them.
    for flag, want in (("1", "ready"), ("0", "crashed")):
        env(flag)
        p = make()
        d = dispatcher(p, Http(OSError("net down")))
        for _ in range(CONSECUTIVE_ERROR_RECYCLE_THRESHOLD):
            await d.dispatch_one_sweep()
        check(f"flag{flag}_after_net_errors_{want}", p.sessions[0].state == want)

    bat = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("bat_armed_once", bat.count("\nset RESILIENT_RAW_DECOUPLED=") == 1
          and "\nset RESILIENT_RAW_DECOUPLED=1\n" in bat)


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
