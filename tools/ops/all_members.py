#!/usr/bin/env python3
"""FX-1210-ALLMEMBER (2026-12-10): "whenever the bot starts, all 3 accounts should be usable".

Pre-launch member gate for run_bot_with_nightly_restart.bat (wrapper start + the exit-87 branch)
and the boot-visibility line app.py prints. Zero browser in this module itself; the only thing it
ever launches is `relogin_one.py <acct> --force` in ensure_armed's hand-login env (LOGIN_ENV), and
only for an account that is NOT a member.

    python tools/ops/all_members.py --phase start   [--runlog <wrapper log>] [--dry-run]
    python tools/ops/all_members.py --phase exit87  [--runlog <wrapper log>]
    python tools/ops/all_members.py --phase recheck [--runlog <wrapper log>]   # classify only, no login ever
    python tools/ops/all_members.py --phase status                              # print the verdict line, no log writes

Member test = ensure_armed.jar_state (+ ensure_armed's profile-guest signals when
ENSURE_ARMED_PROFILE_SIGNALS=1, + a live state/boot_skip_accounts.json entry, which is the boot
probe's own "this profile is signed out" verdict). The token rules are NOT copied: this imports them.

Flags (default OFF in code; the bat arms them):
  TARGET_START_ALL_MEMBERS=off|0|warn|require   unset/0 = this module is a no-op (rc 0).
        warn    auto-repair, then launch with whatever is a member, never block (the armed value).
        require auto-repair, then do not launch until every enabled account is a member (the
                wrapper waits, re-classifying the jars only; bounded -- see bat). Non-default.
  TARGET_ALLMEMBER_MAX_ATTEMPTS=2    typed forced logins per account per wrapper start
  TARGET_ALLMEMBER_CAP_PER_6H=2      typed forced logins per account per 6 h, ensure_armed's own
                                     stamp (state/ensure_armed.json last_forced_login) counts as one
  TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=4  an attempt whose relogin_one output says `typed attempts=0 username_typed=0`
                                     (NOTHING was typed: not the email, not the password) does NOT consume the typed cap
                                     above; it is bounded on its own: at most this many page-opens per account per 6 h
                                     (state/ensure_armed.json all_member_untyped). An attempt that typed the email but
                                     never reached the password step IS a typed attempt. A malformed all_member_untyped
                                     record = cap reached (fail closed). 0 = untyped accounting OFF: every attempt counts
                                     against the typed cap exactly as before 12-13 (it is NOT a kill switch for the gate:
                                     TARGET_START_ALL_MEMBERS=0 is). Default 4 in code; the bat arms 4.
  TARGET_ALLMEMBER_RETRY_DELAY_S=120 spacing between rounds;  TARGET_ALLMEMBER_STAGGER_S=8 between accounts
  TARGET_ALLMEMBER_CLEAR_SKIP=1      clear a verified-member account's boot-skip entry (flag-gated)
  TARGET_ALLMEMBER_BOOT_LINE=1       [ALLMEMBER_BOOT] at boot (read by boot_check); also needs the master flag
  TARGET_ALLMEMBER_BUDGET_S=720      seconds the gate may spend per wrapper START, shared by its phases: the start /
                                     exit87 phase opens a window (state/all_member_budget.json), the later dead phase
                                     spends only what the gate itself has left of it (gate time, not the refresh pass
                                     between them). 0/unset = unbounded. Past it: no new login starts (the unrepaired
                                     accounts are logged), rc 20. A login already started may run to its timeout,
                                     max(60, remaining) s. REAL overrun bound (measured 12-10, budget 720): the worst
                                     start + dead gate time was 793 s = the 60 s timeout floor + the 10 s post-kill
                                     wait + the 8 s stagger, plus state-lock waits -- NOT "at most 60 s". If
                                     state/all_member_budget.json cannot be saved, the dead phase finds no record
                                     and gets a FULL budget again (start + dead can then total ~2x the budget).
  TARGET_ALLMEMBER_PX_HOLD_S=1800    after a PX wall on ANY account, no account gets a typed login for this long
                                     (same home IP: a forced login into a walled IP deepens the wall). 0 = no hold.
                                     ensure_armed (scheduled runs, strict AND legacy force_logins) honours the same hold
                                     and the 6 h walled-account rule: it owns the helper (ensure_armed.px_hold_s).
                                     A PX / needs_code record the state file will not take (3 tries) goes to the
                                     fallback marker state/all_member_hold.json, read by every check above.
  NOTE: state/ensure_armed.disable does NOT stop this gate's forced logins (it only governs ensure_armed's own
        scheduled runs); TARGET_START_ALL_MEMBERS=0 is the switch for the gate.

Exit codes: 0 every enabled account is a member (or the flag is off); 20 not all are.

Retry policy (why 2 attempts, why 6 h): in-bot scripted relogin went 0/6 on 09-28 (every failure left a
GUEST) and a 4x relogin loop on 08-25 degraded two accounts, so the in-bot path stays disabled and this
one is capped at 2 typed logins per account per 6 h INCLUDING ensure_armed's. Each call is made with
RELOGIN_MAX_ATTEMPTS=1, so 2 attempts = 2 typed logins (relogin_one alone would do 3 per call). The forced
login in the hand-login env was 4/4 first try since 10-14 (3/4 since 11-03): a 2nd attempt only buys the
~1-in-4 miss, and nothing buys more. A code prompt (needs_code) or PX wall (px_wall) is never retried
(C-1018-32: a forced login preceded a PX wall in 2 of 3 cases; retrying into it deepens it): both are
persisted per account (state/ensure_armed.json all_member_needs_code / all_member_px_wall) and honoured for 6 h
in EVERY phase, so the dead phase and the next exit-87 cycle do not re-classify the account as a plain guest.
A px_wall record on one account also holds the others: while any px_wall record is younger than
TARGET_ALLMEMBER_PX_HOLD_S (default 1800 s), in this pass and in later phases, no account gets a typed
login (verdict login_failed, with the reason emitted).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# append-if-absent, never insert(0): this module is imported inside app.py's process (worker_pool's boot
# line), where tools/ops or the repo root at the front of sys.path could shadow what app.py imports.
for _p in (str(ROOT), str(HERE)):
    if _p not in sys.path:
        sys.path.append(_p)

import ensure_armed as ea  # noqa: E402  (jar_state / needs_login rules / stamps / LOGIN_ENV live there)

RC_ALL = 0
RC_NOT_ALL = 20
ATTEMPTS_KEY = "all_member_attempts"
UNTYPED_KEY = "all_member_untyped"          # untyped (nothing typed) page-opens: {acct: [epoch, ...]}
NEEDS_CODE_KEY = "all_member_needs_code"
PX_KEY = ea.PX_KEY                          # owned by ensure_armed (it honours the hold too)
BUDGET_FILE = "all_member_budget.json"     # state/: {"started": epoch, "spent": gate seconds this start}
RELOGIN_LOG = ROOT / "logs" / "relogin.log"
SNAP_DIR = ROOT / "state" / "all_member_snap"
SKIP_FILE = ROOT / "state" / "boot_skip_accounts.json"
DEAD_FILE = ROOT / "state" / "all_member_dead.json"
CONFIG = ROOT / "config" / "target_accounts.json"
WINDOW_H = 6.0

V_MEMBER, V_GUEST, V_FAILED = "member", "guest", "login_failed"
V_NOPW, V_CODE, V_PX = "skipped_no_password", "needs_code", "px_wall"


def mode() -> str:
    """'warn' | 'require' | 'off'. Anything else (unset, '0', 'true', ' warn') is off."""
    v = os.environ.get("TARGET_START_ALL_MEMBERS", "0")
    return v if v in ("warn", "require") else "off"


def _env_num(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(str(os.environ.get(name, default)).strip())
    except Exception:
        v = float(default)
    return min(hi, max(lo, v))


def flag_on(name: str) -> bool:
    return os.environ.get(name, "0") == "1"


# -- classification -----------------------------------------------------------

def creds_present(config: Path | None = None) -> dict:
    """{account_id: bool} for ENABLED accounts: a username and a real password are configured.
    Booleans only; nothing from the file is ever logged."""
    config = CONFIG if config is None else config
    out = {}
    try:
        d = json.loads(Path(config).read_text(encoding="utf-8"))
        for a in d.get("accounts", []):
            if isinstance(a, dict) and a.get("enabled", True) and a.get("account_id"):
                pw = str(a.get("password") or "")
                out[a["account_id"]] = bool(a.get("username") and pw and pw != "REPLACE_ME")
    except Exception:
        pass
    return out


def skip_entries(now: float, path: Path | None = None) -> set:
    """Accounts with an UNEXPIRED boot-skip entry (worker_pool format; TTL TARGET_BOOT_SKIP_TTL_H, 12 h,
    clamped 1-48 as worker_pool does). Empty unless TARGET_BOOT_SKIP_FAILED_W1=1 (else the file is not read)."""
    if os.environ.get("TARGET_BOOT_SKIP_FAILED_W1", "0").strip() != "1":
        return set()
    path = SKIP_FILE if path is None else path
    ttl = _env_num("TARGET_BOOT_SKIP_TTL_H", 12, 1, 48) * 3600.0
    out = set()
    try:
        acc = json.loads(Path(path).read_text(encoding="utf-8")).get("accounts") or {}
        for k, e in acc.items():
            try:
                if isinstance(e, dict) and now - float(e.get("ts", 0)) < ttl:
                    out.add(str(k))
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    return out


def _jar_state_safe(path, now):
    """ea.jar_state that never raises: a malformed jar ({"cookies": null}, 5, a non-hashable cookie name ...)
    is (needs_login=True, "jar unreadable (<Type>)") at EVERY call site (FX-1210 F1)."""
    try:
        return ea.jar_state(path, now)
    except Exception as e:
        return True, f"jar unreadable ({type(e).__name__})"


def classify(root: Path | None = None, now: float | None = None, use_profile: bool = True,
             skip_path: Path | None = None, dead: dict | None = None) -> dict:
    """{acct: {"verdict": member|guest, "why": str, "path": Path}} for every enabled account.

    member = ensure_armed.jar_state says the jar can run a member session AND (when use_profile) no
    profile-guest signal (ensure_armed's, flag-gated there) and no live boot-skip entry says the live
    profile is signed out. Everything else is `guest` with the reason in `why`."""
    root = ROOT if root is None else root
    now = time.time() if now is None else now
    skips = skip_entries(now, skip_path) if use_profile else set()
    out = {}
    for acct, path in ea.accounts(root):
        nl, why = _jar_state_safe(path, now)    # malformed jar: guest, capped path
        if nl and why.startswith("jar unreadable ("):
            out[acct] = {"verdict": V_GUEST, "why": why, "path": path, "jar_member": False}
            continue
        jar_member = not nl     # the jar read member BEFORE any dead / boot-skip / profile override
        if not nl and dead and acct in dead:
            nl, why = True, f"live /account check failed in the refresh-only pass (jar: {why})"
        elif not nl and use_profile:
            if acct in skips:
                nl, why = True, f"boot-skip entry in force (the boot login probe failed; jar: {why})"
            elif ea.profile_signals_on():
                try:
                    src = ea.profile_guest_source(acct, now)
                except Exception:
                    src = None
                if src:
                    nl, why = True, f"profile guest per {src} (jar: {why})"
        out[acct] = {"verdict": V_GUEST if nl else V_MEMBER, "why": why, "path": path,
                     "jar_member": jar_member}
    return out


def summary_line(verdicts: dict, tag: str = "ALLMEMBER") -> str:
    """`[ALLMEMBER] members=2/3 primary=member business=member alt-1=login_failed`"""
    n_m = sum(1 for v in verdicts.values() if v == V_MEMBER)
    parts = " ".join(f"{a}={v}" for a, v in verdicts.items())
    return f"[{tag}] members={n_m}/{len(verdicts)} {parts}".rstrip()


# -- attempt accounting (shared with ensure_armed's stamp) --------------------

def _load_state() -> tuple:
    return ea.load_state_strict(ea.STATE)


def _own_list(state: dict, acct: str) -> list:
    mine = state.get(ATTEMPTS_KEY) if isinstance(state, dict) else None
    out = []
    if isinstance(mine, dict) and isinstance(mine.get(acct), list):
        for v in mine[acct]:
            try:
                out.append(float(v))
            except (TypeError, ValueError):
                pass
    return out


def _foreign(own: list, extra: list) -> list:
    """Epochs in `extra` not already represented by an own attempt (within 420 s) or an earlier extra."""
    out = []
    for t in sorted(x for x in extra if x):
        if any(abs(t - o) <= 420.0 for o in own) or any(abs(t - o) <= 420.0 for o in out):
            continue
        out.append(t)
    return out


def recent_attempts(state: dict, acct: str, now: float, window_h: float = WINDOW_H, ext_root=None) -> list:
    """Sorted epochs of typed forced logins for acct inside the window: every entry of this module's own
    list, plus ensure_armed's last_forced_login stamp and a relogin.log "attempt 1/3" line when no own
    attempt accounts for them (within 420 s: one call can leave all three)."""
    own = _own_list(state, acct)
    extra = [float(ea._stamps(state).get(acct, 0.0))]
    if ext_root is not False:
        try:
            extra.append(float(ea.external_login_ts(acct, now, window_h, ext_root)))
        except Exception:
            pass
    allts = own + _foreign(own, extra)
    # a future-dated stamp (clock stepped back) counts as IN window: failing open there bypassed the cap
    return sorted(t for t in allts if t and t >= now - window_h * 3600)


def relogin_log_attempts(acct: str, now: float, window_h: float = WINDOW_H, root=None) -> int:
    """Number of TYPED attempts for acct inside the window in logs/relogin.log (ANY N: one relogin_one call without
    RELOGIN_MAX_ATTEMPTS types up to 3 times). Each "<acct>: attempt N/3" line counts, EXCEPT a call whose own
    "[RESULT] <acct>: FX-1210 actual typed attempts=0 username_typed=0" line follows (12-13: nothing at all was typed)
    and, for a call whose FX line says K typed, the attempt lines beyond max(K, username_typed). No FX line (old log
    lines, a success, ensure_armed's logins) = every attempt line counts: the conservative default. With
    TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=0 every line counts (pre-12-13). See ensure_armed.relogin_groups for how a result
    line is paired with its call. Missing file = 0; unparsable / future timestamps count as in window. RAISES when the
    file exists but cannot be read (the caller fails closed)."""
    root = ea.ROOT if root is None else root
    p = Path(root) / "logs" / "relogin.log"
    if not p.exists():
        return 0
    cut = now - window_h * 3600
    n = 0
    for g in ea.relogin_groups(p, acct):
        for ts, _n in g["lines"][:g["count"]]:
            if ts is None or ts >= cut:
                n += 1
    return n


def attempt_count(state: dict, acct: str, now: float, window_h: float = WINDOW_H, ext_root=None) -> tuple:
    """(n, err): typed logins in the window = max(the state-based count, the relogin.log attempt lines). max, not
    sum: the gate's own login is in both. err = the exception name when relogin.log exists but is unreadable
    (n is then a count that trips every cap: fail closed)."""
    n = len(recent_attempts(state, acct, now, window_h, ext_root))
    if ext_root is False:
        return n, None
    try:
        return max(n, relogin_log_attempts(acct, now, window_h, ext_root)), None
    except Exception as e:
        return 10 ** 6, type(e).__name__


def persist_attempt(acct: str, ts: float, extra_key: str | None = None, cap: int | None = None,
                    ext_root=None, prior_out: dict | None = None) -> str:
    """Merge one attempt into the state file (under ensure_armed's lock): our list AND the shared
    last_forced_login stamp, so ensure_armed's 6 h rule also sees it. Returns 'ok' / 'blocked' / 'fail'
    (mirrors ensure_armed.persist_stamp):
      blocked = `cap` given and the CURRENT file (counted under the lock) already holds >= cap attempts in the
                window: another process won the race since the caller's check -> must not log in;
      fail    = lock not acquired / unreadable / not writable -> must not log in (fail closed)."""
    try:
        with ea._StateLock() as lk:
            if not lk.ok:
                return "fail"
            cur, ok = ea.load_state_strict(ea.STATE)
            if not ok:
                return "fail"
            if cap is not None:
                n_cur, err = attempt_count(cur, acct, ts, ext_root=ext_root)
                if err:
                    return "fail"
                if n_cur >= cap:
                    return "blocked"
            lst = cur.get(ATTEMPTS_KEY)
            if not isinstance(lst, dict):
                lst = {}
            keep = [t for t in (lst.get(acct) or []) if isinstance(t, (int, float)) and ts - t < 24 * 3600]
            lf0 = cur.get("last_forced_login")
            try:
                prior = float((lf0 or {}).get(acct) or 0) if isinstance(lf0, dict) else 0.0
            except (TypeError, ValueError):
                prior = 0.0
            if prior_out is not None:
                prior_out["prior_stamp"] = prior     # read UNDER the lock: what record_untyped restores (H7)
            if prior and not any(abs(prior - o) <= 420.0 for o in keep):
                keep.append(prior)       # ensure_armed's stamp is about to be overwritten: keep it counted
            lst[acct] = keep + [ts]
            cur[ATTEMPTS_KEY] = lst
            lf = cur.get("last_forced_login")
            if not isinstance(lf, dict):
                lf = {}
            try:
                old = float(lf.get(acct) or 0)
            except (TypeError, ValueError):
                old = 0.0
            lf[acct] = max(old, ts)
            cur["last_forced_login"] = lf
            return "ok" if ea.save_json_strict(ea.STATE, cur) else "fail"
    except Exception:
        return "fail"


def untyped_recent(state: dict, acct: str, now: float, window_h: float = WINDOW_H) -> list:
    """Sorted epochs of untyped page-opens for acct inside the window (a future stamp counts as in window)."""
    d = state.get(UNTYPED_KEY) if isinstance(state, dict) else None
    out = []
    if isinstance(d, dict) and isinstance(d.get(acct), list):
        for v in d[acct]:
            try:
                t = float(v)
            except (TypeError, ValueError):
                continue
            if t >= now - window_h * 3600:
                out.append(t)
    return sorted(out)


def untyped_check(state: dict, acct: str, now: float, window_h: float = WINDOW_H) -> tuple:
    """(n_recent, malformed_reason | None). A malformed all_member_untyped record (the key is not a dict, this
    account's value is not a list, or an entry is not a finite number) is reported, not read as 0: the caller treats
    it as the cap reached (fail closed). An absent key / absent account = 0, fine."""
    d = state.get(UNTYPED_KEY) if isinstance(state, dict) else None
    if d is None:
        return 0, None
    if not isinstance(d, dict):
        return 0, f"{UNTYPED_KEY} is a {type(d).__name__}, not a dict"
    v = d.get(acct)
    if v is None:
        return 0, None
    if not isinstance(v, list):
        return 0, f"{UNTYPED_KEY}[{acct}] is a {type(v).__name__}, not a list"
    n = 0
    for x in v:
        if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x or x in (float("inf"), float("-inf")):
            return 0, f"{UNTYPED_KEY}[{acct}] has a non-numeric entry ({type(x).__name__})"
        if x >= now - window_h * 3600:
            n += 1
    return n, None


def record_untyped(acct: str, ts: float) -> bool:
    """The login at `ts` typed nothing: under the state lock take it OUT of the typed accounting (our own list) and
    put it in the untyped list. The shared last_forced_login stamp is rolled back to the value persist_attempt read
    UNDER the lock (stored with the attempt in PRIOR_STAMP) ONLY when the stamp still equals this attempt's own
    timestamp: a stamp ensure_armed wrote since is left alone (H7). False = not done (the attempt then stays counted
    as typed: the conservative direction)."""
    prior_stamp = PRIOR_STAMP.pop((acct, ts), 0.0)
    try:
        with ea._StateLock() as lk:
            if not lk.ok:
                return False
            cur, ok = ea.load_state_strict(ea.STATE)
            if not ok:
                return False
            lst = cur.get(ATTEMPTS_KEY)
            if isinstance(lst, dict) and isinstance(lst.get(acct), list):
                lst[acct] = [t for t in lst[acct] if not (isinstance(t, (int, float)) and abs(t - ts) < 1e-6)]
                cur[ATTEMPTS_KEY] = lst
            lf = cur.get("last_forced_login")
            if isinstance(lf, dict):
                try:
                    cur_stamp = float(lf.get(acct) or 0)
                except (TypeError, ValueError):
                    cur_stamp = 0.0
                if abs(cur_stamp - ts) < 1e-6:        # still OUR stamp: put back what was there before
                    if prior_stamp:
                        lf[acct] = prior_stamp
                    else:
                        lf.pop(acct, None)
                    cur["last_forced_login"] = lf
            ud = cur.get(UNTYPED_KEY)
            ud = ud if isinstance(ud, dict) else {}
            keep = [t for t in (ud.get(acct) or []) if isinstance(t, (int, float)) and ts - t < 24 * 3600]
            ud[acct] = keep + [ts]
            cur[UNTYPED_KEY] = ud
            return bool(ea.save_json_strict(ea.STATE, cur))
    except Exception:
        return False


_TYPED_RX = re.compile(r"FX-1210 actual typed attempts=(\d+)(?: username_typed=(\d+))?")


PRIOR_STAMP: dict = {}      # (acct, attempt ts) -> last_forced_login value read under persist_attempt's lock


def typed_from_output(out: str):
    """K from the LAST `FX-1210 actual typed attempts=K` line of relogin_one's output, else None (unknown:
    treated as typed everywhere)."""
    m = _TYPED_RX.findall(out or "")
    return int(m[-1][0]) if m else None


def result_from_output(out: str):
    """(K, U) of the LAST FX line: K = attempts whose password was submitted, U = attempts that typed the email
    (None when the line lacks username_typed=). (None, None) = no FX line. UNTYPED = K == 0 and U == 0 only: a line
    without username_typed= is a typed one (H2)."""
    m = _TYPED_RX.findall(out or "")
    if not m:
        return None, None
    k, u = m[-1]
    return int(k), (int(u) if u != "" else None)


def _mark_once(key: str, acct: str, ts: float) -> bool:
    try:
        with ea._StateLock() as lk:
            if not lk.ok:
                return False
            cur, ok = ea.load_state_strict(ea.STATE)
            if not ok:
                return False
            d = cur.get(key)
            d = d if isinstance(d, dict) else {}
            d[acct] = ts
            cur[key] = d
            return bool(ea.save_json_strict(ea.STATE, cur))
    except Exception:
        return False


_HOLD_KIND = {PX_KEY: "px_wall", NEEDS_CODE_KEY: "needs_code"}


def _mark(key: str, acct: str, ts: float, tries: int = 3, sleep=time.sleep, spacing: float = 0.5) -> bool:
    """Persist {key: {acct: ts}} under the state lock, `tries` times; when every try fails, write the lock-free
    fallback marker state/all_member_hold.json (px_wall_recent / needs_code_recent / ensure_armed read it too).
    False = NOT persisted anywhere (the caller emits a loud line)."""
    for i in range(max(1, tries)):
        if _mark_once(key, acct, ts):
            return True
        if i + 1 < tries:
            try:
                sleep(spacing)
            except Exception:
                pass
    return bool(ea.write_hold_file(_HOLD_KIND.get(key, key), acct, ts))


def mark_needs_code(acct: str, ts: float) -> bool:
    return _mark(NEEDS_CODE_KEY, acct, ts)


def mark_px_wall(acct: str, ts: float) -> bool:
    return _mark(PX_KEY, acct, ts)


def _recent_rec(state: dict, key: str, kind: str, acct: str, now: float) -> bool:
    d = state.get(key) if isinstance(state, dict) else None
    try:
        t_state = float(d.get(acct) or 0) if isinstance(d, dict) else 0.0
    except (TypeError, ValueError):
        t_state = 0.0
    t = max(t_state, ea.read_hold_file(kind).get(acct, 0.0))
    return bool(t) and now - t < WINDOW_H * 3600


def px_wall_recent(state: dict, acct: str, now: float) -> bool:
    return _recent_rec(state, PX_KEY, "px_wall", acct, now)


def px_hold(state: dict, now: float, hold_s: float, mem: dict | None = None):
    """(acct, age_s) of the newest px_wall record (state file, fallback marker or this pass's `mem`) younger than
    hold_s, else None. One walled account holds every account: same home IP. ensure_armed owns the logic."""
    return ea.px_hold(state, now, hold_s, mem)


def needs_code_recent(state: dict, acct: str, now: float) -> bool:
    return _recent_rec(state, NEEDS_CODE_KEY, "needs_code", acct, now)


# -- the repair ---------------------------------------------------------------

def run_tree(cmd: list, env_extra: dict | None = None, timeout: float = 600) -> tuple:
    """ensure_armed.default_run's contract (rc, output), but a timeout kills the login's whole process tree
    (relogin_one.py AND the Chrome it spawned, psutil descendants of THAT child only, never the bot's).
    rc 124 on timeout. Never raises."""
    import subprocess
    env = dict(os.environ)
    env.update(env_extra or {})
    env.setdefault("PYTHONIOENCODING", "utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = None
    try:
        p = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace", creationflags=flags)
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        n = 0
        try:
            import psutil
            root = psutil.Process(p.pid)
            kids = root.children(recursive=True)
            for q in kids + [root]:
                try:
                    q.kill()
                    n += 1
                except Exception:
                    pass
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        tail = ""
        try:
            o2, _ = p.communicate(timeout=10)
            tail = o2 or ""
        except subprocess.TimeoutExpired as te:
            o2 = te.stdout or te.output
            tail = (o2.decode("utf-8", "replace") if isinstance(o2, bytes) else (o2 or ""))
        except Exception:
            pass
        # keep what the child already printed (a FAILKIND line before the timeout must still classify)
        return 124, tail + f"\ntimeout after {timeout:.0f}s; killed {n} process(es) in the login's tree"
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def read_dead(now: float, max_age_s: float = 3600.0, path: Path | None = None) -> dict:
    """{acct: epoch} the refresh-only relogin pass found with a failed LIVE /account check, recent only."""
    try:
        d = json.loads(Path(DEAD_FILE if path is None else path).read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in d.items() if now - float(v) < max_age_s}
    except Exception:
        return {}


def clear_dead(path: Path | None = None) -> None:
    try:
        Path(DEAD_FILE if path is None else path).unlink()
    except Exception:
        pass


def _snapshot(path: Path, acct: str):
    try:
        if Path(path).exists():
            SNAP_DIR.mkdir(parents=True, exist_ok=True)
            dst = SNAP_DIR / f"{acct}.json.bak"
            shutil.copy2(path, dst)
            return dst
    except Exception:
        pass
    return None


def _restore_if_worse(path: Path, snap, acct: str) -> bool:
    """A failed login must not leave the jar worse than it was (TARGET_RELOGIN_RESTORE_ON_FAIL's
    behaviour for the in-bot path). relogin_one writes the jar only on success, so this normally does
    nothing; it fires if the jar is missing / unreadable / no longer parses after the attempt."""
    try:
        if snap is None or not Path(snap).exists():
            return False
        bad = False
        try:
            json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception:
            bad = True
        if bad:
            shutil.copy2(snap, path)
            return True
    except Exception:
        pass
    return False


def _kind_from(rc, out: str) -> str:
    """relogin_one's own exit code decides: rc 5 = px_wall, rc 4 = needs_code, any other rc = "" (a run that
    ended with some other code never recorded a code / PX verdict, whatever text it printed on the way). Only a
    run with no exit code of its own (rc 124 = killed on the gate's timeout, None / negative) falls back to the
    text: a px_wall FAILKIND wins (the hold is the safer outcome), else the LAST FAILKIND line decides. FAILKIND
    lines of the "signout-incomplete" probe are information, never a verdict (12-13 H3)."""
    if rc == 5:
        return V_PX
    if rc == 4:
        return V_CODE
    if not (rc is None or rc == 124 or (isinstance(rc, int) and rc < 0)):
        return ""
    kinds = re.findall(r"FAILKIND (?!signout-incomplete=)\S+=(\w+)", out or "")
    if "px_wall" in kinds:
        return V_PX
    if kinds and kinds[-1] == "needs_code":
        return V_CODE
    return ""


def _budget_spent_before(root: Path, phase) -> float:
    """Gate seconds already spent in this wrapper start's budget window. Only the dead phase inherits one
    (written by the start / exit87 phase that opened the window); every other phase opens a fresh window.
    A missing / unreadable / over-3-h-old record = 0 (the old per-call budget)."""
    if phase != "dead":
        return 0.0
    try:
        d = json.loads((Path(root) / "state" / BUDGET_FILE).read_text(encoding="utf-8"))
        if time.time() - float(d.get("started", 0)) > 3 * 3600:
            return 0.0
        return max(0.0, float(d.get("spent", 0)))
    except Exception:
        return 0.0


def _budget_record(root: Path, phase, spent: float) -> None:
    try:
        started = time.time()
        if phase == "dead":
            try:
                started = float(json.loads((Path(root) / "state" / BUDGET_FILE).read_text(encoding="utf-8")).get("started", started))
            except Exception:
                pass
        ea.save_json_strict(Path(root) / "state" / BUDGET_FILE, {"started": started, "spent": round(spent, 1)})
    except Exception:
        pass


def repair(root: Path | None = None, now: float | None = None, run=None, sleep=time.sleep,
           dry: bool = False, emit=None, dead: dict | None = None, clock=time.time, phase=None) -> dict:
    """Classify, then give every non-member ONE round-by-round bounded scripted forced login.
    Returns {acct: verdict}. Never raises; never touches a member; never logs in over a live app.py
    (relogin_one refuses itself, rc 2 -> login_failed)."""
    root = ROOT if root is None else root
    now = time.time() if now is None else now
    run = run_tree if run is None else run
    emit = (lambda m: print(m, flush=True)) if emit is None else emit
    cls = classify(root, now, dead=dead)
    verdicts = {a: c["verdict"] for a, c in cls.items()}
    budget = _env_num("TARGET_ALLMEMBER_BUDGET_S", 0, 0, 7200)
    spent0 = _budget_spent_before(root, phase) if budget else 0.0     # gate time earlier phases of this start used
    t_budget0 = clock()
    budget_hit = False
    left_s = lambda: budget - spent0 - (clock() - t_budget0)          # noqa: E731
    over = lambda: bool(budget) and left_s() <= 0                      # noqa: E731
    if budget and spent0:
        emit(f"[ALLMEMBER] budget {budget:.0f}s: {spent0:.0f}s already spent by earlier phases of this start, {max(0.0, left_s()):.0f}s left")
    px_hold_s = ea.px_hold_s()
    px_mem: dict = {}       # px_wall seen in THIS pass (kept even when the state file cannot be written)
    creds = creds_present(root / "config" / "target_accounts.json")
    max_att = int(_env_num("TARGET_ALLMEMBER_MAX_ATTEMPTS", 2, 1, 3))
    cap = int(_env_num("TARGET_ALLMEMBER_CAP_PER_6H", 2, 0, 6))
    ucap = int(_env_num("TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H", 4, 0, 12))     # 0 = untyped accounting OFF (H1)
    delay = _env_num("TARGET_ALLMEMBER_RETRY_DELAY_S", 120, 0, 900)
    stagger = _env_num("TARGET_ALLMEMBER_STAGGER_S", 8, 0, 60)
    state, st_ok = _load_state()
    t_entry = time.time()
    pending = []
    for a, c in cls.items():
        if c["verdict"] == V_MEMBER:
            continue
        emit(f"[ALLMEMBER] {a}: not a member -- {c['why']}")
        if creds and not creds.get(a, False):
            verdicts[a] = V_NOPW
        elif not st_ok:
            verdicts[a] = V_FAILED
            emit(f"[ALLMEMBER] {a}: state/ensure_armed.json unreadable -- fail closed, no login")
        elif needs_code_recent(state, a, now):
            verdicts[a] = V_CODE
            emit(f"[ALLMEMBER] {a}={V_CODE} (recorded within 6 h; not retrying)")
        elif px_wall_recent(state, a, now):
            verdicts[a] = V_PX
            emit(f"[ALLMEMBER] {a}={V_PX} (recorded within 6 h; not retrying)")
        else:
            pending.append(a)
    used = {a: 0 for a in pending}
    for rnd in range(max_att):
        todo = [a for a in pending if verdicts[a] not in (V_MEMBER, V_CODE, V_PX, V_NOPW)]
        todo = [a for a in todo if used[a] == rnd]
        if not todo:
            break
        if over() or (rnd and budget and left_s() - delay <= 0):
            budget_hit = True
            break
        if rnd:
            emit(f"[ALLMEMBER] round {rnd + 1}/{max_att}: waiting {delay:.0f}s before retrying {todo}")
            if not dry:
                sleep(delay)
        for i, a in enumerate(todo):
            if i and stagger and not dry:
                sleep(stagger)
            if over():
                budget_hit = True
                break
            t = now + (time.time() - t_entry)
            state, st_ok2 = _load_state()
            if not st_ok2:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: state/ensure_armed.json unreadable at the cap check -- fail closed, no login")
                used[a] = max_att
                continue
            h = px_hold(state, t, px_hold_s, px_mem)
            if h:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: PX wall on {h[0]} {h[1]:.0f}s ago (hold {px_hold_s:.0f}s, same home IP) "
                     f"-- not typing a login")
                used[a] = max_att
                continue
            n, rl_err = attempt_count(state, a, t, ext_root=root)
            if rl_err:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: logs/relogin.log unreadable ({rl_err}) at the cap check -- fail closed, no login")
                used[a] = max_att
                continue
            if n >= cap:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: forced-login cap reached ({n}/{cap} in 6 h, ensure_armed's stamp counts) -- not logging in")
                used[a] = max_att
                continue
            n_unt, bad_unt = (untyped_check(state, a, t) if ucap > 0 else (0, None))
            if bad_unt:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: untyped record malformed ({bad_unt}) -- fail closed, not opening the login page")
                used[a] = max_att
                continue
            if ucap > 0 and n_unt >= ucap:
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: untyped page-open cap reached ({n_unt}/{ucap} in 6 h: the login page did not "
                     f"offer a username field and nothing was typed) -- not opening the login page again")
                used[a] = max_att
                continue
            if dry:
                emit(f"[ALLMEMBER] {a}: dry-run, would force-login (attempt {used[a] + 1}/{max_att}, {n}/{cap} used in 6 h)")
                continue
            pr_out: dict = {}
            pr = persist_attempt(a, t, cap=cap, ext_root=root, prior_out=pr_out)
            PRIOR_STAMP[(a, t)] = float(pr_out.get("prior_stamp") or 0.0)
            if pr == "blocked":
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: forced-login cap reached (another process logged in first; counted under the "
                     f"state lock, cap {cap} in 6 h) -- not logging in")
                used[a] = max_att
                continue
            if pr != "ok":
                verdicts[a] = V_FAILED
                emit(f"[ALLMEMBER] {a}: attempt stamp not persisted -- fail closed, no login")
                used[a] = max_att
                continue
            if used[a] >= 1 and not cls[a].get("jar_member", False):
                # round 2+: a hand login during the retry delay may have made it a member
                # Known limit (F5): an account whose jar already read member BEFORE this pass (boot-skip /
                # profile-guest / dead case) is typed again in round 2 even if the operator hand-fixed it during
                # the retry delay -- the jar cannot show the difference. Do not hand-login while the gate runs.
                nl0, why0 = _jar_state_safe(cls[a]["path"], time.time())
                if not nl0:
                    verdicts[a] = V_MEMBER
                    emit(f"[ALLMEMBER] {a}: became a member during the retry delay (jar: {why0}) -- no login")
                    continue
            used[a] += 1
            snap = _snapshot(cls[a]["path"], a)
            env = dict(ea.LOGIN_ENV)
            env.update({"RELOGIN_MAX_ATTEMPTS": "1", "TARGET_LOGIN_CLASSIFY": "1"})
            # FX-1213-SIGNOUT: the gate's relogin_one call must carry the flag even from a scheduled task / second shell
            # (not in ea.LOGIN_ENV: test_ensure_armed_money_1019 diffs that env against HEAD, flag-off identical)
            env.setdefault("RELOGIN_SIGNOUT_HARD", os.environ.get("RELOGIN_SIGNOUT_HARD", "1"))
            # FX-1214-PASSKEY: same rule -- no Windows "Choose a passkey" dialog on the gate's typed logins
            env.setdefault("RELOGIN_PASSKEY_SUPPRESS", os.environ.get("RELOGIN_PASSKEY_SUPPRESS", "1"))
            # FX-1214-ENTRY: recover a bounced sign-in page (no login-session cookie) without typing
            env.setdefault("RELOGIN_SIGNIN_RECOVER", os.environ.get("RELOGIN_SIGNIN_RECOVER", "1"))
            emit(f"[ALLMEMBER] {a}: scripted forced login, attempt {used[a]}/{max_att} (home IP, hand-login env)")
            # floor 60 s: a login started with less than that left still gets a workable timeout, so the gate
            # overruns the budget by at most 60 s (the bat comment's worst case counts it)
            tmo = 600.0 if not budget else max(60.0, min(600.0, left_s()))
            rc, out = run([ea.python_exe(root), "relogin_one.py", a, "--force"], env_extra=env, timeout=tmo)
            restored = _restore_if_worse(cls[a]["path"], snap, a)
            nl, after = _jar_state_safe(cls[a]["path"], time.time())
            kind = _kind_from(rc, out)
            typed_n, user_n = result_from_output(out)
            # UNTYPED = the password was not submitted AND the email was not typed (a line without username_typed= is
            # a typed one); ucap == 0 = accounting off: every attempt is a typed one, as before 12-13
            untyped = ucap > 0 and typed_n == 0 and user_n == 0
            if not untyped:
                PRIOR_STAMP.pop((a, t), None)
            if untyped:
                # nothing at all was typed: not a typed login
                if not record_untyped(a, t):
                    emit(f"[ALLMEMBER] WARNING {a}: untyped attempt could NOT be moved out of the typed count "
                         f"(state file) -- it stays counted as typed")
            jar_was_member = cls[a].get("jar_member", False)
            if not nl and (rc == 0 or not jar_was_member):
                # a jar that already read member BEFORE the login (profile-guest, boot-skip or dead-phase
                # case) says nothing about the login: only the login's own exit code does
                # (ensure_armed.force_logins does the same)
                verdicts[a] = V_MEMBER
                emit(f"[ALLMEMBER] {a}: LOGGED IN (rc={rc}; jar: {after})")
                if flag_on("TARGET_ALLMEMBER_CLEAR_SKIP"):
                    clear_skip(a)
            elif kind:
                verdicts[a] = kind
                if kind in (V_CODE, V_PX):
                    ts_k = time.time()
                    if kind == V_PX:
                        px_mem[a] = ts_k
                    if not (mark_needs_code(a, ts_k) if kind == V_CODE else mark_px_wall(a, ts_k)) \
                            and not ea.write_hold_file(_HOLD_KIND[NEEDS_CODE_KEY if kind == V_CODE else PX_KEY], a, ts_k):
                        emit(f"[ALLMEMBER] WARNING {a}: the {kind} record could NOT be persisted to state/ensure_armed.json "
                             f"-- a later phase or the next exit-87 cycle may type another login"
                             + (" (this pass still holds the other accounts)" if kind == V_PX else ""))
                emit(f"[ALLMEMBER] {a}={kind} -- not retrying (rc={rc}; see logs/screenshots/login_stall_post-password*)")
            else:
                verdicts[a] = V_FAILED
                if untyped:
                    try:
                        st_u, _ = _load_state()
                        n_u = len(untyped_recent(st_u, a, t))
                    except Exception:
                        n_u = 0
                    why_u = ("login page did not offer a username field" if "username field NOT found" in (out or "")
                             else "the login stopped before the username step")
                    emit(f"[ALLMEMBER] {a}: {why_u} (nothing typed; untyped {n_u}/{ucap} in 6 h)")
                elif typed_n == 0 and user_n:
                    emit(f"[ALLMEMBER] {a}: the email was typed but the login never reached the password step "
                         f"(no password submitted); counts as a typed attempt")
                emit(f"[ALLMEMBER] {a}: still not a member (rc={rc}; jar: {after}{'; jar restored' if restored else ''})")
    left = [a for a in pending if verdicts[a] == V_GUEST or (verdicts[a] == V_FAILED and used[a] < max_att)]
    if budget and (budget_hit or over()) and left:
        emit(f"[ALLMEMBER] budget {budget:.0f}s spent ({spent0 + clock() - t_budget0:.0f}s of gate time this start): "
             f"no new logins; UNREPAIRED: {left}")
        for a in left:
            verdicts[a] = V_FAILED
    if budget and not dry:
        _budget_record(root, phase, spent0 + max(0.0, clock() - t_budget0))
    return verdicts


def clear_skip(acct: str, path: Path | None = None) -> bool:
    """Drop acct's boot-skip entry (worker_pool format {"accounts": {id: entry}}). Only called for an
    account the gate just VERIFIED as a member by a successful login, never for a jar-only read: the jar
    stays member-shaped while the profile is a guest (TARGET_JAR_GUEST_GUARD, C-1018-20). Never raises."""
    path = SKIP_FILE if path is None else path
    try:
        p = Path(path)
        if not p.exists():
            return False
        acc = (json.loads(p.read_text(encoding="utf-8")).get("accounts") or {})
        if acct not in acc:
            return False
        acc.pop(acct, None)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"accounts": acc}, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        print(f"[BOOT_SKIP] {acct}: cleared from the boot skip list (verified member)", flush=True)
        return True
    except Exception:
        return False


# -- output -------------------------------------------------------------------

def write_everywhere(line: str, runlog: str | None = None) -> None:
    """console + logs/relogin.log (relogin_one's timestamp format) + the wrapper log."""
    print(line, flush=True)
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        RELOGIN_LOG.parent.mkdir(exist_ok=True)
        with open(RELOGIN_LOG, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {line}\n")
    except Exception:
        pass
    if runlog:
        try:
            with open(runlog, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now().strftime('%a %m/%d/%Y %H:%M:%S')}] {line}\n")
        except Exception:
            pass


def boot_line(root: Path | None = None, now: float | None = None) -> str:
    """The app.py boot line, from the jars + the skip list only (no network, no Chrome)."""
    real_log = ea.log
    try:
        # classify -> ensure_armed.profile_guest_source logs "[LOGIN] ... signal void" lines into
        # logs/ensure_armed.log; the app.py boot line must not write that log (or look like a login step)
        ea.log = lambda msg: None
        cls = classify(root, now, use_profile=True)
        return summary_line({a: c["verdict"] for a, c in cls.items()}, tag="ALLMEMBER_BOOT")
    except Exception as e:
        return f"[ALLMEMBER_BOOT] unavailable ({type(e).__name__})"
    finally:
        ea.log = real_log


def banner(verdicts: dict, m: str) -> str:
    """The loud console block for a start that is not all-members. Names the accounts and the exact
    hand command; says what the wrapper does next in this mode."""
    bad = {a: v for a, v in verdicts.items() if v != V_MEMBER}
    if not bad:
        return ""
    bar = "=" * 74
    lines = [bar, f"  ALLMEMBER: {len(verdicts) - len(bad)}/{len(verdicts)} accounts are members -- NOT usable: "
             + ", ".join(f"{a} ({v})" for a, v in bad.items())]
    for a, v in bad.items():
        if v == V_NOPW:
            lines.append(f"    {a}: no password in config/target_accounts.json -- fix the config")
        else:
            lines.append(f"    {a}: python relogin_one.py {a} --manual --force"
                         + ("   <- a verification code is required" if v == V_CODE else ""))
    lines.append("  require mode: the wrapper holds the launch and re-checks the jars (no typed login); "
                 "a hand login releases it." if m == "require" else
                 "  warn mode: launching now with the accounts that ARE members; the hand command above "
                 "needs the bot stopped.")
    lines.append(bar)
    return "\n".join(lines)


def main(argv=None, run=None, sleep=time.sleep) -> int:
    """_main plus a last-resort guard: an unexpected exception is ONE `[ALLMEMBER] internal error <Type>` line
    (never the message / traceback: they could carry jar or config data) and rc 1, so the wrapper still takes
    its old fallback path (rc 0 and 20 are the only 'gate ran' codes)."""
    try:
        return _main(argv, run, sleep)
    except SystemExit:
        raise
    except BaseException as e:
        try:
            print(f"[ALLMEMBER] internal error {type(e).__name__}", flush=True)
        except Exception:
            pass
        return 1


def _main(argv=None, run=None, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--phase", choices=("start", "exit87", "dead", "recheck", "status"), default="start")
    ap.add_argument("--runlog", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    m = mode()
    if m == "off":
        print("[ALLMEMBER] TARGET_START_ALL_MEMBERS is off -- nothing to do")
        return RC_ALL
    if a.phase in ("recheck", "status"):
        cls = classify()
        verdicts = {k: c["verdict"] for k, c in cls.items()}
    elif a.phase == "dead":
        # after the refresh-only `relogin_one.py all`: accounts whose LIVE /account check failed are
        # non-members whatever their jar says. Members whose live check passed are never in the file.
        dead = read_dead(time.time())
        clear_dead()
        if dead:
            write_everywhere(f"[ALLMEMBER] live check failed for {sorted(dead)} -- same capped forced login", a.runlog)
        verdicts = repair(run=run, sleep=sleep, dry=a.dry_run, emit=lambda s: write_everywhere(s, a.runlog), dead=dead,
                          phase="dead")
    else:
        clear_dead()        # a stale record from an earlier pass must not leak into this start
        verdicts = repair(run=run, sleep=sleep, dry=a.dry_run, emit=lambda s: write_everywhere(s, a.runlog),
                          phase=a.phase)
    line = summary_line(verdicts)
    if a.phase == "status":
        print(line)
    else:
        write_everywhere(f"{line} phase={a.phase} mode={m}", a.runlog)
        bn = banner(verdicts, m)
        if bn:
            print(bn, flush=True)
            if a.runlog:
                try:
                    with open(a.runlog, "a", encoding="utf-8") as f:
                        f.write(bn + "\n")
                except Exception:
                    pass
    return RC_ALL if verdicts and all(v == V_MEMBER for v in verdicts.values()) else (
        RC_NOT_ALL if verdicts else RC_ALL)


if __name__ == "__main__":
    sys.exit(main())
