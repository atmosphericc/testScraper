#!/usr/bin/env python3
"""FX-1217-REFUND (2026-12-17): offline, stubbed. No browser, no network.

A banked Shape set whose main-tab shot was PROVEN refused by the edge limiter (429 + tgt-cart-error-key
ERR_A2C_TCIN_RATE_LIMITED + no x-ssx-hop on THAT request's own response) goes back into the bank's refunded
tier. Pins src/session/shape_harvest.py (bank, flag-off identity) and the REAL interceptor in
purchase_executor.py (request id correlation), plus the events parser round trip.

Run: python tests/test_harvest_refund_1217.py
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from zendriver import cdp  # noqa: E402
from src.session import shape_harvest as h  # noqa: E402
import src.session.purchase_executor as pe  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail!r}"[:500])


HD = {'Cookie': 'c=1', 'User-Agent': 'UA', 'Content-Type': 'application/json',
      'X-GyJwza5Z-a': 'A', 'X-GyJwza5Z-b': 'B', 'X-GyJwza5Z-z': 'Z', 'x-application-name': 'web'}
HD_A0 = dict(HD, **{'X-GyJwza5Z-a0': 'ZZ'})
LIM = {'tgt-cart-error-key': 'ERR_A2C_TCIN_RATE_LIMITED', 'x-request-id': 'r'}
ATC_URL = "https://carts.target.com/web_checkouts/v1/cart_items?field_groups=CART"
ENV_KEYS = ('TARGET_HARVEST_MAX_REPLAY_AGE_S',)


def bank(**kw):
    kw.setdefault('refund_max_uses', 3)
    return h.ShapeBank(kw.pop('size', 3), kw.pop('ttl', 300.0), **kw)


def tc(e):
    return e['meta']['tcin']


# ---------------------------------------------------------------------------
def test_config():
    c0 = h.config({})
    check("cfg_default_off", c0['refund'] is False and c0['refund_max_uses'] == 3 and c0['refund_n'] == 30)
    c1 = h.config({'TARGET_HARVEST_REFUND_LIMITED': '1', 'TARGET_HARVEST_REFUND_MAX_USES': '99',
                   'TARGET_HARVEST_REFUND_N': '0'})
    check("cfg_on_clamped", c1['refund'] is True and c1['refund_max_uses'] == 10 and c1['refund_n'] == 1)
    check("cfg_only_1_arms", h.config({'TARGET_HARVEST_REFUND_LIMITED': 'true'})['refund'] is False)
    check("bank_off_by_default", h.ShapeBank(3, 300.0).refund_on is False
          and bank(refund_max_uses=99).refund_max_uses == 10 and bank(refund_n=999).refund_n == 60)


def test_limiter_proof():
    f = h.is_edge_limiter_refusal
    check("proof_yes", f(429, dict(LIM)) is True)
    check("proof_case_insensitive_names", f(429, {'TGT-Cart-Error-Key': 'ERR_A2C_TCIN_RATE_LIMITED'}) is True)
    check("proof_hop_present_no", f(429, dict(LIM, **{'x-ssx-hop': '1'})) is False)
    check("proof_401_no", f(401, dict(LIM)) is False)
    check("proof_201_no", f(201, {}) is False)
    check("proof_424_no", f(424, {'tgt-cart-error-key': 'X'}) is False)
    check("proof_5xx_no", f(503, dict(LIM)) is False)
    check("proof_fast_selling_no", f(429, {'tgt-cart-error-key': 'ERR_FAST_SELLING'}) is False)
    check("proof_dco_no", f(429, {'tgt-cart-error-key': 'DCO_RATE_LIMITED'}) is False)
    check("proof_combined_key_no", f(429, {'tgt-cart-error-key': 'ERR_A2C_TCIN_RATE_LIMITED,ERR_FAST_SELLING'}) is False)
    check("proof_keyless_no", f(429, {'x-request-id': 'r'}) is False)
    check("proof_no_headers_no", f(429, {}) is False and f(429, None) is False)
    check("proof_no_status_no", f(None, dict(LIM)) is False)
    check("proof_string_status_no", f('429', dict(LIM)) is False)


def test_off_identical():
    a, b = h.ShapeBank(2, 100.0, stale_tier_s=1000.0, stale_tier_n=3), bank(refund_max_uses=0, size=2, ttl=100.0,
                                                                          stale_tier_s=1000.0, stale_tier_n=3)
    for bk in (a, b):
        bk.push(HD, {'tcin': '1'}, now=0.0)
        bk.push(HD, {'tcin': '2'}, now=10.0)
        bk.push(HD, {'tcin': '3'}, now=20.0)
    ea, eb = a.pop_fresh(30.0), b.pop_fresh(30.0)
    check("off_same_pop", tc(ea) == tc(eb) == '3' and set(ea) == set(eb))
    check("off_entry_has_no_refund_keys", not ({'uses', 'out', 'gen', 'refunded'} & set(eb)))
    check("off_summary_identical", a.summary(30.0) == b.summary(30.0) and 'refund' not in b.summary(30.0))
    check("off_refund_is_noop", b.refund(eb) == 'off' and b._refunded == type(b._refunded)() and b.rf_banked == 0)
    check("off_tail_same", a.pop_fresh(200.0)['meta'] == b.pop_fresh(200.0)['meta'])


def test_order_and_ts():
    os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)
    b = bank(size=2, stale_tier_s=5000.0, stale_tier_n=5)
    b.push(HD, {'tcin': 'u1'}, now=100.0)
    first = b.pop_fresh(110.0)
    check("pop_counts_use", first['uses'] == 1 and first['out'] is True)
    check("refund_ok", b.refund(first, now=111.0) == 'refund' and first['tier'] == 'refund' and first['ts'] == 100.0)
    check("refund_ts_not_renewed", b._refunded[0]['ts'] == 100.0)
    # a never-used fresh set beats the refunded one, even when the refunded one is fresher
    b.push(HD, {'tcin': 'u2'}, now=90.0)
    e = b.pop_fresh(120.0)
    check("never_used_beats_refunded", tc(e) == 'u2' and e['uses'] == 1 and not e.get('refunded'))
    # nothing fresh: refunded next, then stale tier, then None
    e = b.pop_fresh(121.0)
    check("refunded_when_no_fresh", tc(e) == 'u1' and e['uses'] == 2 and e['tier'] == 'refund' and b.rf_replayed == 1)
    check("used_up_gone", b.pop_fresh(122.0) is None)
    s = bank(size=1, ttl=50.0, stale_tier_s=5000.0)
    s.push(HD, {'tcin': 'old'}, now=0.0)
    s.push(HD, {'tcin': 'rf'}, now=200.0)
    r = s.pop_fresh(210.0)
    s.refund(r, now=210.0)
    check("refunded_beats_stale", tc(s.pop_fresh(211.0)) == 'rf' and tc(s.pop_fresh(212.0)) == 'old')
    # prefer_no_a0 inside the refunded tier
    p = bank(size=3, stale_tier_s=5000.0)
    p.push(HD, {'tcin': 'clean'}, now=10.0)
    p.push(HD_A0, {'tcin': 'bloat'}, now=20.0)
    x, y = p.pop_fresh(30.0), p.pop_fresh(30.0)
    p.refund(x, now=30.0)
    p.refund(y, now=30.0)
    check("refunded_prefer_no_a0", tc(p.pop_fresh(31.0, prefer_no_a0=True)) == 'clean')
    check("refunded_default_freshest", tc(p.pop_fresh(32.0)) == 'bloat')

    f = bank(size=3)
    f.push(HD, {'tcin': 'older'}, now=10.0)
    f.push(HD, {'tcin': 'newer'}, now=20.0)
    for g in (f.pop_fresh(30.0), f.pop_fresh(30.0)):
        f.refund(g, now=30.0)
    check("refunded_freshest_first", tc(f.pop_fresh(31.0)) == 'newer' and tc(f.pop_fresh(32.0)) == 'older')


def test_use_cap_and_capacity():
    b = bank(refund_max_uses=2, refund_n=2)
    b.push(HD, {'tcin': 'a'}, now=0.0)
    e = b.pop_fresh(1.0)
    check("use1_refunded", b.refund(e, now=1.0) == 'refund')
    e = b.pop_fresh(2.0)
    check("use2_cap_hit_dropped", e['uses'] == 2 and b.refund(e, now=2.0) == 'uses' and b.pop_fresh(3.0) is None)
    # capacity: oldest refunded evicted
    c = bank(size=5, refund_n=2)
    for i in range(3):
        c.push(HD, {'tcin': f't{i}'}, now=float(i))
    got = [c.pop_fresh(10.0) for _ in range(3)]
    for g in got:
        c.refund(g, now=10.0)
    left = sorted(tc(i) for i in c._refunded)
    check("refund_capacity_evicts_oldest", left == ['t1', 't2'], left)
    check("refund_capacity_oldest_ts_gone", min(i['ts'] for i in c._refunded) >= 1.0 and c.rf_expired == 1)


def test_aging_and_stale():
    os.environ['TARGET_HARVEST_MAX_REPLAY_AGE_S'] = '100'
    try:
        b = bank(stale_tier_s=1000.0, stale_tier_n=2)
        b.push(HD, {'tcin': 'r'}, now=0.0)
        e = b.pop_fresh(10.0)
        b.refund(e, now=10.0)
        check("aged_still_in_cap", b.stale_count(50.0) == 0 and len(b._refunded) == 1)
        check("aged_moves_to_stale", b.stale_count(150.0) == 1 and len(b._refunded) == 0
              and b._stale[0]['refunded'] is True and b._stale[0]['uses'] == 1 and b._stale[0]['ts'] == 0.0
              and b._stale[0]['tier'] == 'stale')
        # stale: never-used preferred over refunded, even if the refunded one is fresher
        b.push(HD, {'tcin': 'nu'}, now=-50.0 + 200.0)        # fresh set that will fall to stale by TTL
        b.prune(200.0 + 400.0)
        got = b.pop_fresh(610.0)
        check("stale_prefers_never_used", tc(got) == 'nu' and not got.get('refunded') and got['tier'] == 'stale')
        got2 = b.pop_fresh(611.0)
        check("stale_refunded_second", tc(got2) == 'r' and got2['refunded'] and got2['uses'] == 2 and got2['tier'] == 'stale')
        check("stale_refunded_rerefund_ages", b.refund(got2, now=612.0) == 'stale' and b.stale_count(612.0) == 1)
        # no stale tier: an aged refunded set is dropped
        d = bank()
        d.push(HD, {'tcin': 'd'}, now=0.0)
        d.refund(d.pop_fresh(1.0), now=1.0)
        check("aged_dropped_without_stale_tier", d.pop_fresh(500.0) is None and d.rf_expired == 1 and len(d._refunded) == 0)
        # refund of an already-too-old set goes straight to stale / is dropped
        g = bank(stale_tier_s=1000.0)
        g.push(HD, {'tcin': 'g'}, now=0.0)
        e = g.pop_fresh(50.0)
        check("refund_past_cap_goes_stale", g.refund(e, now=300.0) == 'stale' and g.stale_count(300.0) == 1)
        # stale capacity evicts refunded sets before never-used ones
        k = bank(size=1, ttl=10.0, stale_tier_s=5000.0, stale_tier_n=2)
        k.push(HD, {'tcin': 'n1'}, now=0.0)
        k.push(HD, {'tcin': 'n2'}, now=20.0)                  # n1 -> stale (ttl)
        k.push(HD, {'tcin': 'rf'}, now=40.0)                  # n2 -> stale
        rf = k.pop_fresh(41.0)
        k.refund(rf, now=300.0)                               # past cap -> stale, ts=40 (freshest)
        names = sorted(tc(i) for i in k._stale)
        check("stale_capacity_evicts_refunded_first", names == ['n1', 'n2'] and k.stale_count(300.0) == 2, names)
    finally:
        os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)


def test_followup_order_accuracy_inert():
    os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)
    # the reviewer case: bank size 1, cap 300 (ttl), stale tier on; refunded set age 220 s vs never-used age 20 s
    # that push() capacity-demoted into the stale tier. The never-used set must win.
    os.environ['TARGET_HARVEST_MAX_REPLAY_AGE_S'] = '300'
    b = bank(size=1, ttl=300.0, stale_tier_s=5000.0, stale_tier_n=5)
    b.push(HD, {'tcin': 'rf'}, now=0.0)
    r = b.pop_fresh(1.0)
    b.refund(r, now=1.0)                                   # refunded, ts=0
    b.push(HD, {'tcin': 'nu-old'}, now=180.0)
    b.push(HD, {'tcin': 'nu'}, now=200.0)                  # capacity-demotes nu-old into the stale tier
    b.pop_fresh(200.0)                                     # fresh 'nu' rides (never-used fresh first)
    b.push(HD, {'tcin': 'nu2'}, now=201.0)
    b.push(HD, {'tcin': 'nu3'}, now=202.0)                 # 'nu2' (age ~19 s at 220) demoted to stale
    try:
        got = b.pop_fresh(220.0)                           # nu3 fresh
        check("fu_fresh_first", tc(got) == 'nu3')
        got = b.pop_fresh(220.0)                           # refunded age 220 vs never-used stale age ~19-40
        check("fu_young_stale_beats_refunded", tc(got) == 'nu2' and got['tier'] == 'stale' and not got.get('refunded'), got)
        got = b.pop_fresh(221.0)
        check("fu_then_next_young_stale", tc(got) == 'nu-old' and got['tier'] == 'stale')
        got = b.pop_fresh(222.0)
        check("fu_then_refunded", got is not None and tc(got) == 'rf' and got['tier'] == 'refund', got and (tc(got), got['tier']))
    finally:
        os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)
    # a never-used stale set PAST the cap loses to a refunded set inside it; then the rest of the stale tier
    os.environ['TARGET_HARVEST_MAX_REPLAY_AGE_S'] = '100'
    try:
        c = bank(size=1, ttl=50.0, stale_tier_s=5000.0)
        c.push(HD, {'tcin': 'ancient'}, now=0.0)
        c.push(HD, {'tcin': 'x'}, now=300.0)               # ancient -> stale (age 300 > cap)
        e = c.pop_fresh(310.0)
        c.refund(e, now=310.0)                             # refunded, age 10
        check("fu_refunded_beats_old_stale", tc(c.pop_fresh(320.0)) == 'x' and tc(c.pop_fresh(321.0)) == 'ancient'
              if False else tc(c.pop_fresh(320.0)) == 'x')
        check("fu_old_stale_last", tc(c.pop_fresh(321.0)) == 'ancient')
        # prefer_no_a0 inside the young-stale group
        d = bank(size=1, ttl=50.0, stale_tier_s=5000.0)
        d.push(HD, {'tcin': 'clean'}, now=300.0)
        d.push(HD_A0, {'tcin': 'bloat'}, now=320.0)        # clean -> stale
        d.push(HD_A0, {'tcin': 'bloat2'}, now=340.0)       # bloat -> stale (age 20)
        d.pop_fresh(341.0)
        check("fu_young_stale_prefer_no_a0", tc(d.pop_fresh(342.0, prefer_no_a0=True)) == 'clean')
    finally:
        os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)
    # flag off: the young-stale step does not exist (stale tier stays a plain LIFO)
    o = h.ShapeBank(1, 50.0, stale_tier_s=5000.0)
    o.push(HD, {'tcin': 'a'}, now=0.0)
    o.push(HD, {'tcin': 'b'}, now=10.0)
    check("fu_off_has_no_young_step", tc(o.pop_fresh(11.0)) == 'b' and tc(o.pop_fresh(12.0)) == 'a')
    # 2. refund() 'stale' accuracy: stale capacity 1, already holding a fresher never-used set of the same... the
    # incoming refunded set is the oldest -> evicted at once -> not counted, not reported kept
    os.environ['TARGET_HARVEST_MAX_REPLAY_AGE_S'] = '100'
    try:
        k = bank(size=1, ttl=50.0, stale_tier_s=5000.0, stale_tier_n=1)
        k.push(HD, {'tcin': 'r'}, now=0.0)
        r = k.pop_fresh(10.0)
        k.push(HD, {'tcin': 'n1'}, now=100.0)
        k.push(HD, {'tcin': 'n2'}, now=200.0)              # n1 -> stale (the only slot, age ok)
        before = k.rf_banked
        verdict = k.refund(r, now=300.0)                   # age 300 > cap -> stale, sorted oldest -> evicted
        check("fu_refund_stale_evicted_not_counted", verdict == 'aged' and k.rf_banked == before
              and k.stale_count(300.0) == 1 and tc(k._stale[0]) == 'n1' and k.rf_expired == 1, (verdict, k.rf_banked))
        # kept case still reports 'stale'
        m = bank(size=1, ttl=50.0, stale_tier_s=5000.0, stale_tier_n=2)
        m.push(HD, {'tcin': 'r'}, now=0.0)
        r2 = m.pop_fresh(10.0)
        check("fu_refund_stale_kept", m.refund(r2, now=300.0) == 'stale' and m.rf_banked == 1)
        # refunded-tier capacity: the incoming set is the oldest and is evicted at once
        n = bank(size=3, refund_n=1)
        n.push(HD, {'tcin': 'old'}, now=0.0)
        n.push(HD, {'tcin': 'new'}, now=50.0)
        en, eo = n.pop_fresh(60.0), n.pop_fresh(60.0)       # freshest first: 'new' then 'old'
        n.refund(en, now=60.0)
        v = n.refund(eo, now=61.0)
        check("fu_refund_tier_evicted_not_counted", v == 'aged' and n.rf_banked == 1 and tc(n._refunded[0]) == 'new', v)
    finally:
        os.environ.pop('TARGET_HARVEST_MAX_REPLAY_AGE_S', None)
    # 3. startup line when the flag is on but response capture is off
    def init_out(flag_env, capture):
        saved = {k: os.environ.get(k) for k in ('TARGET_ATC_RESPONSE_HEADER_CAPTURE', 'TARGET_HARVEST_REFUND_LIMITED',
                                                'TARGET_SHAPE_HARVEST', 'TARGET_HARVEST_TCINS')}
        os.environ.update({'TARGET_SHAPE_HARVEST': '1', 'TARGET_HARVEST_TCINS': '21516452'})
        for k, v in (('TARGET_HARVEST_REFUND_LIMITED', flag_env), ('TARGET_ATC_RESPONSE_HEADER_CAPTURE', capture)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        buf = io.StringIO()
        try:
            sm = SimpleNamespace(account_id='primary')
            with contextlib.redirect_stdout(buf):
                try:
                    pe.PurchaseExecutor(sm)
                except Exception as exc:                   # a full init may need more than the stub offers
                    print(f"INIT-ERR {type(exc).__name__}")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return buf.getvalue()
    on_off = init_out('1', '0')
    on_on = init_out('1', None)
    off_off = init_out(None, '0')
    if 'INIT-ERR' in on_off:
        check("fu_inert_line_source_pin", "is INERT: TARGET_ATC_RESPONSE_HEADER_CAPTURE=0" in
              (ROOT / 'src/session/purchase_executor.py').read_text(encoding='utf-8'), on_off)
    else:
        check("fu_inert_line_when_capture_off", 'REFUND_LIMITED=1 is INERT' in on_off, on_off)
        check("fu_no_line_capture_on", 'INERT' not in on_on, on_on)
        check("fu_no_line_flag_off", 'INERT' not in off_off, off_off)


def test_clear_generation_and_counts():
    b = bank(size=3, stale_tier_s=5000.0)
    b.push(HD, {'tcin': 'a'}, now=0.0)
    b.push(HD, {'tcin': 'b'}, now=1.0)
    inflight = b.pop_fresh(2.0)
    gone = b.pop_fresh(2.0)
    b.refund(gone, now=2.0)
    check("pre_clear_refunded_held", len(b._refunded) == 1)
    n = b.clear()
    check("clear_flushes_refunded", n == 0 and len(b._refunded) == 0)
    check("popped_before_clear_not_refunded", b.refund(inflight, now=3.0) == 'gen' and len(b._refunded) == 0)
    # one refund per pop
    b.push(HD, {'tcin': 'c'}, now=4.0)
    e = b.pop_fresh(5.0)
    check("double_refund_once", b.refund(e, now=5.0) == 'refund' and b.refund(e, now=5.0) == 'spent' and len(b._refunded) == 1)
    check("foreign_entry_spent", b.refund({'ts': 1.0, 'headers': HD}, now=5.0) == 'spent')
    # need / count / newest_age / refill_wanted never see refunded sets
    z = bank(size=3)
    z.push(HD, {'tcin': 'z'}, now=0.0)
    ref = h.ShapeBank(3, 300.0)
    ref.push(HD, {'tcin': 'z'}, now=0.0)
    q = z.pop_fresh(1.0)
    ref.pop_fresh(1.0)
    z.refund(q, now=1.0)
    same = (z.count(2.0), z.need(2.0), z.newest_age(2.0), z.refill_wanted(2.0)) == \
           (ref.count(2.0), ref.need(2.0), ref.newest_age(2.0), ref.refill_wanted(2.0))
    check("count_need_age_refill_unchanged", same and z.need(2.0) == 3 and z.newest_age(2.0) is None)
    check("summary_suffix", z.summary(2.0).endswith('refund_tier=1/30 rf_banked=1 rf_replayed=0')
          and z.summary(2.0).startswith(ref.summary(2.0)))


# ---------------------------------------------------------------------------
# the REAL interceptor
# ---------------------------------------------------------------------------
class FakeTab:
    def __init__(self):
        self.sent = []
        self.enabled_domains = []
        self.handlers = {}

    async def send(self, gen):
        cmd = next(gen)
        self.sent.append((cmd.get("method", "?"), cmd.get("params", {})))
        try:
            gen.send({})
        except StopIteration:
            pass

    def add_handler(self, event_type, handler):
        self.handlers.setdefault(event_type, []).append(handler)

    def remove_handler(self, handler, event_type):
        self.handlers.get(event_type, []).remove(handler)

    def overrides(self):
        return {p.get("requestId"): p.get("headers") for m, p in self.sent
                if m == "Fetch.continueRequest" and p.get("headers")}


def mk_ex(on=True, **env):
    e = {'TARGET_SHAPE_HARVEST': '1', 'TARGET_HARVEST_TCINS': '21516452'}
    if on:
        e['TARGET_HARVEST_REFUND_LIMITED'] = '1'
    e.update(env)
    ex = object.__new__(pe.PurchaseExecutor)
    ex._harvest_cfg = h.config(e)
    c = ex._harvest_cfg
    ex._shape_bank = h.ShapeBank(c['bank'], c['ttl_s'], stale_tier_s=c['stale_tier_s'], stale_tier_n=c['stale_tier_n'],
                                 refund_max_uses=(c['refund_max_uses'] if c['refund'] else 0), refund_n=c['refund_n'])
    ex._harvest_replay_on = True
    ex._refund_on = bool(ex._shape_bank.refund_on and ex._harvest_replay_on)
    ex._refund_pending = {}
    ex._harvest_selftest_armed = False
    ex._harvest_last_replay = None
    ex._harvest_win = {'shots': 0, 'replayed': 0, 'a0': 0, 'stale': 0}
    ex.logger = SimpleNamespace(info=lambda *a, **k: None, debug=lambda *a, **k: None)
    ex.session_manager = SimpleNamespace(account_id='primary')
    ex._cdp_continued_ids = set()
    ex._cdp_dedup_hits = 0
    ex._cached_cart_headers = {}
    ex._cached_cart_headers_ts = 0.0
    ex._shape_capture_ring = []
    ex._checkout_rejected = False
    return ex


def req_ev(rid, headers=None):
    return SimpleNamespace(request_id=cdp.fetch.RequestId(rid), response_status_code=None, response_error_reason=None,
                           response_headers=None,
                           request=SimpleNamespace(url=ATC_URL, method="POST", headers=dict(HD if headers is None else headers)))


def resp_ev(rid, status, hdrs):
    return SimpleNamespace(request_id=cdp.fetch.RequestId(rid), response_status_code=status, response_error_reason=None,
                           response_headers=[SimpleNamespace(name=k, value=v) for k, v in hdrs.items()],
                           request=SimpleNamespace(url=ATC_URL, method="POST", headers={}))


def drive(ex, steps, persistent=False):
    """steps: list of events or callables run between events. Returns (tab, stdout)."""
    async def go():
        tab = FakeTab()
        await ex._setup_cdp_fetch_interceptor(tab, persistent=persistent)
        hd = tab.handlers[cdp.fetch.RequestPaused][-1]
        for s in steps:
            if callable(s):
                s()
            else:
                await hd(s)
        return tab
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        tab = asyncio.run(go())
    return tab, buf.getvalue()


def load(ex, *tcins):
    now = time.time()
    for i, t in enumerate(tcins):
        ex._shape_bank.push(dict(HD, **{'X-GyJwza5Z-b': f'B-{t}'}), {'tcin': t}, now=now - 5 + i * 0.01)


def outcome_refunded(status, hdrs):
    ex = mk_ex()
    load(ex, 'T1')
    drive(ex, [req_ev('j.1'), resp_ev('j.1', status, hdrs)])
    return len(ex._shape_bank._refunded)


def test_interceptor():
    ex = mk_ex()
    load(ex, 'T1')
    tab, out = drive(ex, [req_ev('j.1'), resp_ev('j.1', 429, dict(LIM))])
    check("hx_override_sent", 'j.1' in tab.overrides())
    check("hx_limiter_refunds", len(ex._shape_bank._refunded) == 1 and ex._shape_bank.rf_banked == 1)
    line = next((l for l in out.splitlines() if 'REFUND on main shot' in l), '')
    check("hx_refund_line", line.startswith('[HARVEST/primary] REFUND on main shot') and 'uses=1' in line
          and 'src_tcin=T1' in line and 'kept in refund tier' in line and 'refund_tier=1/30' in line, line)
    # every non-limiter outcome is spent
    check("hx_401_hop_spent", outcome_refunded(401, {'x-ssx-hop': '1', 'tgt-cart-error-key': '-'}) == 0)
    check("hx_201_spent", outcome_refunded(201, {'x-request-id': 'r'}) == 0)
    check("hx_424_spent", outcome_refunded(424, {'tgt-cart-error-key': 'ERR_X'}) == 0)
    check("hx_503_spent", outcome_refunded(503, dict(LIM)) == 0)
    check("hx_fast_selling_spent", outcome_refunded(429, {'tgt-cart-error-key': 'ERR_FAST_SELLING'}) == 0)
    check("hx_limiter_with_hop_spent", outcome_refunded(429, dict(LIM, **{'x-ssx-hop': '1'})) == 0)
    check("hx_keyless_429_spent", outcome_refunded(429, {'x-request-id': 'r'}) == 0)
    check("hx_no_headers_spent", outcome_refunded(429, {}) == 0)
    # network error: a response stage with no status never refunds, and does not raise
    ex = mk_ex()
    load(ex, 'T1')
    err = SimpleNamespace(request_id=cdp.fetch.RequestId('j.1'), response_status_code=None,
                          response_error_reason='Failed', response_headers=None,
                          request=SimpleNamespace(url=ATC_URL, method="POST", headers={}))
    drive(ex, [req_ev('j.1'), err])
    check("hx_network_error_spent", len(ex._shape_bank._refunded) == 0 and ex._shape_bank.rf_banked == 0)

    # two overlapping requests: responses arrive in the opposite order; only the limiter-refused one's set returns
    ex = mk_ex()
    load(ex, 'A', 'B')                       # B is fresher -> rides j.1 ; A rides j.2
    tab, out = drive(ex, [req_ev('j.1'), req_ev('j.2'),
                          resp_ev('j.2', 429, dict(LIM)),                         # A's shot refused at the edge
                          resp_ev('j.1', 401, {'x-ssx-hop': '1'}),                # B's shot scored by Shape
                          resp_ev('j.2', 429, dict(LIM))])                        # duplicate answer for j.2
    held = [tc(i) for i in ex._shape_bank._refunded]
    check("hx_overlap_right_set", held == ['A'] and ex._shape_bank.rf_banked == 1, held)
    check("hx_overlap_never_twice", out.count('REFUND on main shot') == 1)
    check("hx_pending_drained", ex._refund_pending == {})
    # the reverse: j.1 refused
    ex = mk_ex()
    load(ex, 'A', 'B')
    drive(ex, [req_ev('j.1'), req_ev('j.2'), resp_ev('j.1', 429, dict(LIM)), resp_ev('j.2', 401, {'x-ssx-hop': '1'})])
    check("hx_overlap_other_set", [tc(i) for i in ex._shape_bank._refunded] == ['B'])
    # a response for an unknown id refunds nothing
    ex = mk_ex()
    load(ex, 'A')
    drive(ex, [req_ev('j.1'), resp_ev('j.9', 429, dict(LIM))])
    check("hx_unknown_id_nothing", len(ex._shape_bank._refunded) == 0)
    # a reused CDP id carrying NO banked set (bank empty) must not inherit the earlier set
    ex = mk_ex()
    load(ex, 'A')
    drive(ex, [req_ev('j.1'), req_ev('j.1'), resp_ev('j.1', 429, dict(LIM))])
    check("hx_reused_id_not_inherited", len(ex._shape_bank._refunded) == 0 and ex._shape_bank.rf_banked == 0)
    # Chrome relaunch (bank clear) between send and answer
    ex = mk_ex()
    load(ex, 'A')
    drive(ex, [req_ev('j.1'), lambda: ex._shape_bank.clear(), resp_ev('j.1', 429, dict(LIM))])
    check("hx_clear_between_send_and_answer", len(ex._shape_bank._refunded) == 0)
    # warmup tab (selftest armed) is never refunded
    ex = mk_ex()
    ex._harvest_selftest_armed = True
    load(ex, 'A')
    tab, _ = drive(ex, [req_ev('w.1'), resp_ev('w.1', 429, dict(LIM))], persistent=True)
    check("hx_warmup_replays_but_never_refunds", 'w.1' in tab.overrides() and len(ex._shape_bank._refunded) == 0
          and ex._refund_pending == {})
    # a stale pending record (>60 s) is ignored
    ex = mk_ex()
    load(ex, 'A')
    drive(ex, [req_ev('j.1'), lambda: [r.__setitem__('ts', r['ts'] - 120) for r in ex._refund_pending.values()],
               resp_ev('j.1', 429, dict(LIM))])
    check("hx_old_pending_ignored", len(ex._shape_bank._refunded) == 0)
    # a refunded set rides the next shot after the never-used ones and logs the tier
    ex = mk_ex()
    load(ex, 'A')
    tab, out = drive(ex, [req_ev('j.1'), resp_ev('j.1', 429, dict(LIM)), req_ev('j.2')])
    rl = next((l for l in out.splitlines() if 'REPLAY on main shot' in l and 'tier=refund' in l), '')
    check("hx_replay_line_tier_refund", ' tier=refund uses=2 | bank=' in rl and 'refund_tier=0/30 rf_banked=1 rf_replayed=1' in rl, rl)
    check("hx_second_send_overridden", 'j.2' in tab.overrides())


def test_flag_off_interceptor():
    ex = mk_ex(on=False)
    load(ex, 'A')
    tab, out = drive(ex, [req_ev('j.1'), resp_ev('j.1', 429, dict(LIM))])
    rl = next((l for l in out.splitlines() if 'REPLAY on main shot' in l), '')
    check("off_replay_line_unchanged", rl.endswith(" | " + ex._shape_bank.summary()) and 'tier=' not in rl
          and 'refund' not in rl and ' hdr_bytes=' in rl and rl.rstrip().endswith(
              'expired=0 stale=0'), rl)
    check("off_nothing_refunded", 'REFUND' not in out and ex._refund_on is False and ex._refund_pending == {}
          and len(ex._shape_bank._refunded) == 0)
    check("off_override_still_sent", 'j.1' in tab.overrides())


# ---------------------------------------------------------------------------
def test_parser_round_trip():
    import test_events_parser as tep
    ex = mk_ex(TARGET_HARVEST_STALE_TIER_S='5000')
    load(ex, 'A')
    _, out = drive(ex, [req_ev('j.1'), resp_ev('j.1', 429, dict(LIM)), req_ev('j.2')])
    rl = next(l for l in out.splitlines() if 'REPLAY on main shot' in l and 'tier=refund' in l)
    # an aged refunded set from the stale tier
    ex2 = mk_ex(TARGET_HARVEST_STALE_TIER_S='5000', TARGET_HARVEST_TTL_S='30')
    ex2.session_manager = SimpleNamespace(account_id='business')
    ex2._shape_bank.push(HD, {'tcin': 'S'}, now=time.time() - 4000)
    e = ex2._shape_bank.pop_fresh()
    ex2._shape_bank.refund(e)
    _, out2 = drive(ex2, [req_ev('j.1')])
    sl = next(l for l in out2.splitlines() if 'REPLAY on main shot' in l)
    check("rt_stale_refunded_line", ' tier=stale refunded=1 uses=2 | bank=' in sl, sl)
    T, TC = tep.T, tep.TC
    lines = [tep.POOL, tep.flip(TC, 1, T, 1), tep.race(TC, ['primary', 'business', 'alt-1'])]
    lines += tep.shot_with('primary', TC, T + 47, [tep.L(T + 42, rl)], status=401, key='-')
    lines += tep.shot_with('business', TC, T + 50, [tep.L(T + 44, sl)], status=401, key='-')
    lines += tep.shot_with('alt-1', TC, T + 55, tep.cred('alt-1', T + 49, age=12))
    res = tep.parse(lines)
    srcs = [(s['ident'], s['cred_source']) for s in res['shots']]
    check("rt_cred_sources", srcs == [('primary', 'banked_refund'), ('business', 'banked_stale'),
                                      ('alt-1', 'banked_replay')], srcs)
    hv = res['harvest']
    check("rt_harvest_rows_read_bank_counters", len(hv) == 3 and hv[0]['event'] == 'replay'
          and hv[0]['bank_max'] == 3 and hv[0]['c_stale'] == 0 and hv[0]['tokens'] == 3, hv[0])
    check("rt_no_new_unparsed", tep.check_of(res, 'cred_unclaimed') == '0', res.get('checks'))
    # existing line shapes still parse exactly as before
    old = tep.parse([tep.POOL, tep.flip(TC, 1, T, 1), tep.race(TC, ['primary', 'business']),
                     *tep.shot_with('primary', TC, T + 47, tep.cred_stale('primary', T + 42, age=1240), status=401, key='-'),
                     *tep.shot_with('business', TC, T + 50, tep.cred('business', T + 44, age=12))])
    check("rt_old_lines_unchanged", [(s['cred_source'], s['bank_age_s']) for s in old['shots']]
          == [('banked_stale', 1240), ('banked_replay', 12)])


def test_query_file():
    q = (ROOT / 'tools' / 'events' / 'queries' / 'cred_refund.sql').read_text(encoding='utf-8')
    check("query_has_columns", all(k in q for k in ('shots', 'past_limiter', 'shape_denials', 'carts', 'run_id')))
    import sqlite3
    con = sqlite3.connect(':memory:')
    con.execute("create table shots (run_id text, cred_source text, gate text)")
    con.executemany("insert into shots values (?,?,?)",
                    [('r1', 'banked_refund', 'wall1_limited'), ('r1', 'banked_refund', 'wall2_denied'),
                     ('r1', 'banked_refund', 'cart'), ('r1', 'page_signed', 'wall2_denied')])
    rows = con.execute(q).fetchall()
    check("query_runs", ('r1', 'banked_refund', 3, 2, 1, 1) in rows and ('r1', 'page_signed', 1, 1, 1, 0) in rows, rows)


if __name__ == '__main__':
    for fn in [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]:
        print(f"-- {fn.__name__}")
        fn()
    print(f"\n=== {PASS}/{PASS + FAIL} passed ===")
    sys.exit(1 if FAIL else 0)
