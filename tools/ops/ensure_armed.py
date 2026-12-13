#!/usr/bin/env python3
"""Keep the bot up and logged in for every overnight drop window, with no hand steps.

Why (C-1014-10, 2026-10-14): 09-20 -> 10-14 the bot was buy-ready for 51.6% of the
00:00-06:00 CT hours -- 10 nights nothing ran (the previous run had been stopped and
nothing restarted it) and on 10-14 every launch exited 87 because accounts were GUEST
(relogin_one.py's validate-first pass cannot see a guest, C-1014-02).

    python tools/ops/ensure_armed.py                 # evening mode (the scheduled task)
    python tools/ops/ensure_armed.py --mode exit87   # from the wrapper's exit-87 branch
    python tools/ops/ensure_armed.py --dry-run [--json]

evening  (Windows Task Scheduler, 23:15 and 01:30 CT):
         bot up, younger than --max-age-h and the newest run's boot_check GREEN -> nothing.
         Otherwise: stop it (bot_ctl), give every GUEST / signed-out account ONE scripted
         forced login (the env that went 2/2 on 10-14), start it (bot_ctl), follow
         boot_check to GREEN / RED. A member account is never force-logged-in.
exit87   (run_bot_with_nightly_restart.bat, exit 87 branch; app.py has exited, the wrapper
         is still alive): the same rate-limited forced login for GUEST accounts only --
         never stops or starts anything.

Rate limit: one forced login per account per --login-gap-h (6 h) -- typed logins are
Shape-scored and a storm burns the account (~0/25 historically; 2/2 on 10-14).
ENSURE_ARMED_PROFILE_SIGNALS=1 (default off; anything but exactly "1" is off; C-1018-20, 2026-10-19):
an account whose jar FILE reads member (TARGET_JAR_GUEST_GUARD keeps it so) but whose live Chrome
PROFILE is guest also needs the forced login when, in the last 20 min, logs/relogin.log's newest
"[RESULT] <acct>:" line says "GUEST (sut=G)" or the newest run log shows "[BOOT_SKIP] <acct> (Worker 1) recorded" /
"<acct> failed the boot login probe". Same 6 h cap, same LOGIN_ENV, same force_logins() path.
Hardening (C-1019, guestprof-v2) -- ACTIVE ONLY WITH THE FLAG ON. Flag off keeps the pre-1019 (d937b524)
decisions verbatim (lenient state read, in-memory cap, swallowed save, no relogin.log count, no void rule);
the only flag-off change is the [FLAGS] log line. With the flag on:
  - the 6 h cap re-reads state/ensure_armed.json right before every forced login and merges its stamp
    under a lock (never overwrites another process's); a younger stamp already in the file at write time
    blocks the login (persist_stamp 'blocked');
  - it fails CLOSED when the state file cannot be read, is corrupt (incl. a non-dict last_forced_login),
    cannot be locked / written / read back: no forced login, no stop of a running bot for a login
    (evening() probes a lock + write + read-back of the state file before it may stop a bot for a login --
    log line "[LOGIN] state/ensure_armed.json not writable -- not restarting for a forced login");
  - it also counts a login that happened outside ensure_armed: the newest "[ACCOUNT] <acct>: attempt 1/3"
    line in logs/relogin.log inside the gap. Limits: that is the TYPED-login mode only -- a hand login
    (relogin_one.py manual mode) logs [MANUAL]/[RESULT] and never "attempt 1/3", so it does NOT count;
  - evening mode re-evaluates need / eligible from fresh state AFTER the boot_check follow (up to ~12 min);
  - either profile signal is void when a NEWER relogin.log [RESULT] line for that account is a success
    without the GUEST label. Caveat: relogin_one.py prints "already logged in" WITHOUT the GUEST label
    whenever TARGET_JAR_GUEST_GUARD=1 is not set in its env (LOGIN_ENV and the bat set it; an ad-hoc run may
    not), and such a line voids a real signal;
  - the consequence of failing closed: a corrupt state file blocks every forced login (and the stop for
    one) until it is repaired or deleted -- log line "[LOGIN] state/ensure_armed.json unreadable or corrupt".
ENSURE_ARMED_STATUS_FAILCLOSED=1 (default off; anything but exactly "1" is off; M-1019-01, 2026-10-19): when
"bot_ctl status --json" yields no usable answer (timeout rc 124, non-JSON, exception: "running" is None),
evening() logs "[STATUS] bot_ctl status failed -- not touching the bot or any login this run: <tail>", records
action "status-unknown" in state/ensure_armed_last.json and returns 1 BEFORE any forced login, stop or start.
Flag off keeps today's behaviour (an unknown status reads as "not running" -> forced logins -> start).
ENSURE_ARMED_ROWLOG=1 (default off; exactly "1"): when boot_verdict() maps a boot_check to a non-GREEN verdict it
logs one "[BOOTROWS] <verdict> fails=[<row ids>] warns=<n> buy_markers=<k>/<total>" line parsed from
"boot_check.py --json" (never changes the verdict). Both flags: the bat AND the user environment (setx) must carry
the SAME value, and neither is armed anywhere yet. Kill: "=0" in the bat, then
"reg delete HKCU\\Environment /v ENSURE_ARMED_STATUS_FAILCLOSED /f" (same for ENSURE_ARMED_ROWLOG).
Every run starts with one "[FLAGS] ENSURE_ARMED_PROFILE_SIGNALS=<raw|unset> -> profile_signals=<on|off>" line,
followed by one "[FLAGS] ENSURE_ARMED_STATUS_FAILCLOSED=<raw|unset> -> status_failclosed=<on|off>" line.
Opt out for a night: create state/ensure_armed.disable (any content).
Log: logs/ensure_armed.log; last result: state/ensure_armed_last.json.
Exit codes: 0 ok / nothing to do, 1 the boot ended RED or a step failed, 2 disabled.
"""
from __future__ import annotations

import argparse
import json
import re
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

STATE = ROOT / "state" / "ensure_armed.json"
LAST = ROOT / "state" / "ensure_armed_last.json"
DISABLE = ROOT / "state" / "ensure_armed.disable"
LOG = ROOT / "logs" / "ensure_armed.log"
RUNS = ROOT / "logs" / "runs"
# The scripted forced login that worked 2/2 on 2026-10-14 (CURRENT_STATE, AGENTIC section).
LOGIN_ENV = {"RELOGIN_SKIP_PROXY": "1", "TARGET_UA_MODE": "engine",
             "TARGET_FP_CHROMIUM": "0", "TARGET_JAR_GUEST_GUARD": "1"}
MEMBER_SUT = ("R", "M", "MEMBER")
RECENT_MIN = 20          # a profile-guest signal older than this is stale (ENSURE_ARMED_PROFILE_SIGNALS)
GUEST_LABEL = "GUEST (sut=G)"


def python_exe(root: Path | None = None) -> str:
    """The interpreter the wrapper uses (.venv, then venv), else this one."""
    root = ROOT if root is None else root
    for d in (".venv", "venv"):
        p = root / d / "Scripts" / "python.exe"
        if p.exists():
            return str(p)
    return sys.executable


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_json(p: Path, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(p: Path, data) -> None:
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, p)
    except OSError:
        pass


_GATE_OWNED_KEYS = ("all_member_px_wall", "all_member_needs_code", "all_member_attempts", "all_member_untyped")


def save_state_preserving(state: dict) -> None:
    """FX-1210-ALLMEMBER: the non-strict whole-file save of state/ensure_armed.json must not erase keys this
    process never loaded (all_members.py keeps `all_member_attempts` / `all_member_needs_code` there, and may
    have written them since this process read the file). Disk keys absent from `state` are kept; per-account
    stamp maps merge to the newest value; `state` otherwise wins (the pre-existing behaviour)."""
    try:
        cur = load_json(STATE, {})
        merged = dict(cur) if isinstance(cur, dict) else {}
        for k, v in (state or {}).items():
            if k in _GATE_OWNED_KEYS and k in merged:
                continue        # written only by all_members.py: the DISK value is always newer than a snapshot
            old = merged.get(k)
            if isinstance(v, dict) and isinstance(old, dict) and k in ("last_forced_login",):
                m = dict(old)
                for a, t in v.items():
                    try:
                        m[a] = max(float(t or 0), float(old.get(a) or 0))
                    except (TypeError, ValueError):
                        m[a] = t
                merged[k] = m
            else:
                merged[k] = v
        save_json(STATE, merged)
    except Exception:
        save_json(STATE, state)


def load_state_strict(p: Path) -> tuple:
    """(data, ok). A missing file is ok ({}); a file that exists but cannot be read / parsed / is not a
    JSON object is NOT ok (locked, corrupt, a directory ...). The rate cap fails CLOSED on not-ok."""
    try:
        if not p.exists():
            return {}, True
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}, False
        if "last_forced_login" in d and not isinstance(d["last_forced_login"], dict):
            return {}, False        # a list / string where the stamps belong: corrupt -> fail closed (no stop, no login)
        return d, True
    except Exception:
        return {}, False


def save_json_strict(p: Path, data) -> bool:
    """Atomic write that REPORTS failure (save_json swallows it)."""
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


# -- FX-1210-ALLMEMBER PX hold (owned HERE; tools/ops/all_members.py imports it, nothing is duplicated) --------
PX_KEY = "all_member_px_wall"            # state/ensure_armed.json {acct: epoch} written by the gate
HOLD_FILE = "all_member_hold.json"       # state/ fallback marker {"px_wall": {...}, "needs_code": {...}} (no lock)
PX_HOLD_DEFAULT_S = 1800.0
PX_RECORD_WINDOW_S = 6 * 3600.0


def px_hold_s() -> float:
    """TARGET_ALLMEMBER_PX_HOLD_S (default 1800, clamped 0-21600): after a PX wall on ANY account no account is
    typed a login for this long (same home IP). 0 = no hold."""
    try:
        v = float(str(os.environ.get("TARGET_ALLMEMBER_PX_HOLD_S", PX_HOLD_DEFAULT_S)).strip())
    except Exception:
        v = PX_HOLD_DEFAULT_S
    return min(21600.0, max(0.0, v))


def hold_path() -> Path:
    return STATE.with_name(HOLD_FILE)


def read_hold_file(kind: str) -> dict:
    """{acct: epoch} for kind ('px_wall' | 'needs_code') from the fallback marker; {} on any problem."""
    try:
        d = json.loads(hold_path().read_text(encoding="utf-8"))
        m = d.get(kind) if isinstance(d, dict) else None
        out = {}
        for k, v in (m.items() if isinstance(m, dict) else ()):
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        return out
    except Exception:
        return {}


def write_hold_file(kind: str, acct: str, ts: float) -> bool:
    """Atomic, lock-free fallback record for a PX / needs_code mark the state file would not take."""
    try:
        p = hold_path()
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        if not isinstance(d, dict):
            d = {}
        m = d.get(kind)
        m = m if isinstance(m, dict) else {}
        m[acct] = ts
        d[kind] = m
        return save_json_strict(p, d)
    except Exception:
        return False


def px_records(state, mem: dict | None = None) -> dict:
    """{acct: newest px_wall epoch} from the state key, the fallback marker and this pass's memory."""
    recs = {}
    src = state.get(PX_KEY) if isinstance(state, dict) and isinstance(state.get(PX_KEY), dict) else {}
    for part in (src, read_hold_file("px_wall"), mem or {}):
        for a, ts in part.items():
            try:
                recs[a] = max(recs.get(a, 0.0), float(ts))
            except (TypeError, ValueError):
                continue
    return recs


def px_hold(state, now: float, hold_s: float | None = None, mem: dict | None = None):
    """(acct, age_s) of the newest px_wall record younger than hold_s (default px_hold_s()), else None."""
    hold_s = px_hold_s() if hold_s is None else hold_s
    best = None
    for a, ts in px_records(state, mem).items():
        age = now - ts
        if hold_s > 0 and age < hold_s and (best is None or age < best[1]):
            best = (a, age)
    return best


def px_block(state, acct: str, now: float):
    """Log text when a forced login for acct must NOT be typed (a PX record), else None.
    Any account walled < px_hold_s() ago holds all; the walled account itself is held for 6 h."""
    try:
        h = px_hold(state, now)
        if h:
            return f"PX wall on {h[0]} {h[1]:.0f}s ago -- hold, not typing a login"
        ts = px_records(state).get(acct)
        if ts and now - ts < PX_RECORD_WINDOW_S:
            return f"PX wall on {acct} {now - ts:.0f}s ago -- hold, not typing a login (walled account, 6 h)"
    except Exception:
        pass
    return None


def _stamps(d) -> dict:
    lf = d.get("last_forced_login") if isinstance(d, dict) else None
    out = {}
    if isinstance(lf, dict):
        for k, v in lf.items():
            try:
                out[k] = float(v or 0)
            except (TypeError, ValueError):
                out[k] = 0.0
    return out


class _StateLock:
    """Cross-process lock for the read-modify-write of state/ensure_armed.json: an O_EXCL lock file,
    stolen when older than STALE_S (a crashed holder). Not acquired within `wait_s` -> `.ok` is False and
    the caller fails CLOSED (no login)."""
    STALE_S = 30.0

    def __init__(self, path: Path | None = None, wait_s: float = 5.0):
        self.path = Path(str(STATE) + ".lock") if path is None else path
        self.wait_s, self.ok, self._fd = wait_s, False, None

    def __enter__(self):
        end = time.time() + self.wait_s
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            return self
        while True:
            try:
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                self.ok = True
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.STALE_S:
                        self.path.unlink()
                        continue
                except Exception:
                    pass
            except Exception:
                return self
            if time.time() >= end:
                return self
            time.sleep(0.05)

    def __exit__(self, *exc):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass
            try:
                self.path.unlink()
            except Exception:
                pass
        return False


def persist_stamp(acct: str, ts: float, gap_h: float | None = None) -> str:
    """Merge acct's stamp into the CURRENT state file (other keys / accounts, incl. another process's
    stamps, are kept), under a lock, and read it back. Returns 'ok' / 'blocked' / 'fail':
      blocked = the file ALREADY holds a stamp for acct younger than gap_h (another process won the race
                between the caller's read and this write) -> the caller must not log in;
      fail    = lock not acquired / file unreadable / not writable / read-back mismatch -> must not log in."""
    try:
        with _StateLock() as lk:
            if not lk.ok:
                return "fail"
            cur, ok = load_state_strict(STATE)
            if not ok:
                return "fail"
            lf = cur.get("last_forced_login")
            if not isinstance(lf, dict):
                lf = {}
            try:
                old = float(lf.get(acct) or 0)
            except (TypeError, ValueError):
                old = 0.0
            if gap_h is not None and old and ts - old < gap_h * 3600:
                return "blocked"
            lf[acct] = max(old, ts)
            cur["last_forced_login"] = lf
            if not save_json_strict(STATE, cur):
                return "fail"
            back, ok = load_state_strict(STATE)
            return "ok" if ok and abs(_stamps(back).get(acct, 0.0) - lf[acct]) < 1e-6 else "fail"
    except Exception:
        return "fail"


def state_stamp_writable() -> bool:
    """True when a stamp CAN be persisted right now: under the lock, write the current state back and read
    it back identical. evening() asks this BEFORE it stops a running bot for a forced login -- a stop that
    ends with 'stamp not persisted' (no login) would only bounce a GREEN bot for nothing."""
    try:
        with _StateLock() as lk:
            if not lk.ok:
                return False
            cur, ok = load_state_strict(STATE)
            if not ok or not save_json_strict(STATE, cur):
                return False
            back, ok = load_state_strict(STATE)
            return bool(ok and back == cur)
    except Exception:
        return False


def untyped_cap() -> int:
    """TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H (default 4, 0..12; unparsable = 4). 0 = untyped accounting OFF: every
    attempt counts against the typed cap exactly as before 12-13 (no untyped list, no FX-line exemption)."""
    try:
        v = float(str(os.environ.get("TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H", 4)).strip())
    except Exception:
        v = 4.0
    return int(min(12, max(0, v)))


_RELOGIN_CALL_MAX_S = 700.0      # relogin_one's deadman is 600 s: a result line this much newer than a group's first
                                 # attempt line cannot belong to it
_RELOGIN_FX_GAP_S = 60.0         # an FX line belongs to the non-FX [RESULT] line only if it follows within this


def relogin_groups(path, acct: str, untyped_on: bool | None = None) -> list:
    """Parse logs/relogin.log into one group per relogin_one call for `acct`:
    {"lines": [(ts_or_None, N), ...] the "[ACCOUNT] acct: attempt N/3" lines, "typed": K | None,
     "user": U | None, "untyped": bool, "count": int}.
    The call's "[RESULT] acct: FX-1210 actual typed attempts=K [username_typed=U]" line pairs with the open group.
    UNTYPED = K == 0 AND U == 0 (12-13: nothing at all was typed; a line without username_typed= is a typed one).
    `count` = attempts that count against the typed cap: 0 for an untyped group, max(K, U) lines when the FX line
    carries U, K lines for an old-format line with K > 0, every line otherwise (no FX line = the conservative default).
    untyped_on=False (TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=0) ignores FX lines: every line counts.
    Call identity (12-13 verifier): a group is closed by a new "attempt 1/3", by that account's "[ACCOUNT] === acct |"
    header, and by any non-FX "[RESULT] acct:" line (an FX line may follow it immediately and pairs). An FX line pairs
    only with an open group whose first attempt line is <= 700 s older (both timestamps must parse); an FX line with no
    open group is ignored. RAISES when the file cannot be read (callers decide whether to fail closed)."""
    on = untyped_cap() > 0 if untyped_on is None else bool(untyped_on)
    a = re.escape(acct)
    rx_att = re.compile(rf"\[ACCOUNT\] {a}: attempt (\d+)/3")
    rx_hdr = re.compile(rf"\[ACCOUNT\] === {a} \|")
    rx_fx = re.compile(rf"\[RESULT\] {a}: FX-1210 actual typed attempts=(\d+)(?: username_typed=(\d+))?")
    rx_res = re.compile(rf"\[RESULT\] {a}:")
    groups, cur = [], None
    res_ts = None            # set right after a non-FX result line: the very next line may be its FX line

    def fin(g):
        k, u, n = g["typed"], g["user"], len(g["lines"])
        g["untyped"] = bool(on and k == 0 and u == 0)
        if not on or k is None:
            g["count"] = n
        elif g["untyped"]:
            g["count"] = 0
        elif u is not None:
            g["count"] = min(n, max(k, u))
        else:
            g["count"] = n if k == 0 else min(n, k)

    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            pending, res_ts = res_ts, None
            m = rx_fx.search(ln)
            if pending is not None and not m:
                cur = None           # the non-FX result line closed the call and no FX line followed it
            if m:
                ok = False
                if cur is not None:
                    t_fx, t_first = _parse_ts(ln), cur["lines"][0][0] if cur["lines"] else None
                    if pending is not None:          # directly after the call's own non-FX result line
                        ok = (pending is not False and t_fx is not None and 0 <= t_fx - pending <= _RELOGIN_FX_GAP_S
                              and t_first is not None and 0 <= t_fx - t_first <= _RELOGIN_CALL_MAX_S)
                    else:
                        ok = (t_fx is not None and t_first is not None and 0 <= t_fx - t_first <= _RELOGIN_CALL_MAX_S)
                    if ok:
                        cur["typed"] = int(m.group(1))
                        cur["user"] = int(m.group(2)) if m.group(2) is not None else None
                    cur = None
                continue
            if rx_hdr.search(ln):
                cur = None
                continue
            m = rx_att.search(ln)
            if m:
                n = int(m.group(1))
                if cur is None or n == 1:
                    cur = {"lines": [], "typed": None, "user": None, "untyped": False, "count": 0}
                    groups.append(cur)
                cur["lines"].append((_parse_ts(ln), n))
                continue
            if rx_res.search(ln):
                if cur is not None:
                    t = _parse_ts(ln)
                    res_ts = t if t is not None else False
                continue
    for g in groups:
        fin(g)
    return groups


def external_login_ts(acct: str, now: float, gap_h: float, root: Path | None = None) -> float:
    """Epoch of the newest "[ACCOUNT] <acct>: attempt 1/3" line in logs/relogin.log that lies inside the
    gap window (a forced / typed login that happened outside ensure_armed: pre-drop, hand login ...),
    else 0.0. Guarded: any read problem -> 0.0 (logged)."""
    root = ROOT if root is None else root
    try:
        p = root / "logs" / "relogin.log"
        if not p.exists():
            return 0.0
        best = 0.0
        for g in relogin_groups(p, acct):
            if g["untyped"]:
                continue        # 12-13: a relogin_one call that typed NOTHING (no email, no password) is not a typed login
            for ts, n in g["lines"]:
                if n == 1 and ts is not None and now - gap_h * 3600 <= ts <= now + 60.0:
                    best = max(best, ts)
        return best
    except Exception as e:
        log(f"[LOGIN] {acct}: relogin.log attempt scan failed: {e!r}")
        return 0.0


def effective_prev(acct: str, stamp_maps: list, now: float, gap_h: float) -> tuple:
    """(epoch of the latest known forced login for acct, source). Sources: every stamp map given
    (state file / in-memory) and an external relogin.log attempt inside the gap."""
    best, src = 0.0, "none"
    for m in stamp_maps:
        if not isinstance(m, dict):
            continue
        try:
            v = float(m.get(acct) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > best:
            best, src = v, "stamp"
    ext = external_login_ts(acct, now, gap_h)
    if ext > best:
        best, src = ext, "relogin.log attempt"
    return best, src


# ── account state (zero browser; the same jar facts check_session_readiness reads) ──

def accounts(root: Path | None = None) -> list:
    """[(account_id, jar path)] for enabled accounts."""
    root = ROOT if root is None else root
    cfg = load_json(root / "config" / "target_accounts.json", {})
    out = [(a["account_id"], root / a["session_path"]) for a in cfg.get("accounts", [])
           if a.get("enabled", True) and a.get("account_id") and a.get("session_path")]
    return out or [("primary", root / "target.json"), ("business", root / "target-2.json"),
                   ("alt-1", root / "target-3.json")]


def _jwt_sut(value) -> str:
    from src.jar_guard import _claims
    c = _claims(value)
    return str(c.get("sut") or c.get("user_type") or "").upper()


def jar_state(path: Path, now: float | None = None) -> tuple:
    """(needs_login, why). needs_login only for a jar that cannot start a member session:
    missing / unreadable, no or expired login-session, or signed out (guest idToken and no
    member accessToken). A member whose 4 h token merely expired is NOT a login case --
    the wrapper's start pass re-mints it (CURRENT_STATE)."""
    now = time.time() if now is None else now
    data = load_json(path, None)
    if not isinstance(data, dict):
        return True, "jar missing or unreadable"
    cks = {c.get("name"): c for c in data.get("cookies", []) if isinstance(c, dict)}
    ls = cks.get("login-session")
    if not ls:
        return True, "login-session missing"
    try:
        exp = float(ls.get("expires") or 0)
    except (TypeError, ValueError):
        exp = 0.0
    if 0 < exp < now:
        return True, "login-session expired"
    at, idt = cks.get("accessToken"), cks.get("idToken")
    at_sut = _jwt_sut(at.get("value")) if at else ""
    id_sut = _jwt_sut(idt.get("value")) if idt else ""
    if at_sut in MEMBER_SUT or id_sut in MEMBER_SUT:
        return False, f"member (accessToken sut={at_sut or '-'}, idToken sut={id_sut or '-'})"
    if id_sut == "G" or at_sut == "G":
        return True, f"signed out: guest token (accessToken sut={at_sut or '-'}, idToken sut={id_sut or '-'})"
    return False, f"no member/guest token saved (sut {at_sut or '-'}/{id_sut or '-'}) -- start pass re-mints"


# -- profile-guest signals (C-1018-20): the jar FILE stays member under TARGET_JAR_GUEST_GUARD while
# the live Chrome PROFILE is guest, so jar_state() alone sees "nothing to fix" and the exit-87 loop
# never ends. Opt-in (ENSURE_ARMED_PROFILE_SIGNALS=1); every read is guarded.

def profile_signals_on() -> bool:
    """Exactly '1' turns it on; unset / '0' / ' 1' / 'true' / anything else is off."""
    return os.environ.get("ENSURE_ARMED_PROFILE_SIGNALS", "0") == "1"


def status_failclosed_on() -> bool:
    """Exactly '1' turns it on; unset / '0' / ' 1' / 'true' / anything else is off."""
    return os.environ.get("ENSURE_ARMED_STATUS_FAILCLOSED", "0") == "1"


def rowlog_on() -> bool:
    """Exactly '1' turns it on; unset / '0' / ' 1' / 'true' / anything else is off."""
    return os.environ.get("ENSURE_ARMED_ROWLOG", "0") == "1"


_FLAGS_LOGGED = False


def log_flags() -> None:
    """Two '[FLAGS] ...' lines per process (PROFILE_SIGNALS, then STATUS_FAILCLOSED), first thing in every run (both modes), so the Task Scheduler
    environment question (does a setx user variable reach the pythonw task?) is answered by the log.
    Idempotent per process; never raises."""
    global _FLAGS_LOGGED
    if _FLAGS_LOGGED:
        return
    _FLAGS_LOGGED = True
    try:
        raw = os.environ.get("ENSURE_ARMED_PROFILE_SIGNALS")
        shown = "unset" if raw is None else (raw if raw != "" else "(empty)")
        log(f"[FLAGS] ENSURE_ARMED_PROFILE_SIGNALS={shown} -> profile_signals={'on' if profile_signals_on() else 'off'}")
    except Exception:
        pass
    try:
        raw = os.environ.get("ENSURE_ARMED_STATUS_FAILCLOSED")
        shown = "unset" if raw is None else (raw if raw != "" else "(empty)")
        log(f"[FLAGS] ENSURE_ARMED_STATUS_FAILCLOSED={shown} -> status_failclosed={'on' if status_failclosed_on() else 'off'}")
    except Exception:
        pass


def _parse_ts(text: str):
    """Leading ISO local timestamp of a log line -> epoch, or None."""
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})", text or "")
    if not m:
        return None
    try:
        return datetime.fromisoformat(m.group(1).replace(" ", "T")).timestamp()
    except ValueError:
        return None


def newest_relogin_result(acct: str, root: Path | None = None):
    """(epoch|None, line) of the newest '[RESULT] <acct>:' line in logs/relogin.log, or None when
    the file is missing or has no such line. Raises only on a real read error (callers guard)."""
    root = ROOT if root is None else root
    p = root / "logs" / "relogin.log"
    if not p.exists():
        return None
    tag = f"[RESULT] {acct}:"
    newest = None
    with open(p, encoding="utf-8", errors="replace") as f:
        for ln in f:
            if tag in ln:
                newest = ln.rstrip()
    if newest is None:
        return None
    return _parse_ts(newest), newest


def newest_success_ts(acct: str, root: Path | None = None):
    """Largest timestamp (by the line's own time, not file order) of a '[RESULT] <acct>:' line that
    reports a success WITHOUT the GUEST label ('LOGGED IN' / 'already logged in'), else None."""
    root = ROOT if root is None else root
    p = root / "logs" / "relogin.log"
    if not p.exists():
        return None
    tag = f"[RESULT] {acct}:"
    best = None
    with open(p, encoding="utf-8", errors="replace") as f:
        for ln in f:
            if tag in ln and GUEST_LABEL not in ln and ("LOGGED IN" in ln or "already logged in" in ln):
                ts = _parse_ts(ln)
                if ts is not None and (best is None or ts > best):
                    best = ts
    return best


def _recent(ts, now: float) -> bool:
    return ts is not None and -60.0 <= now - ts <= RECENT_MIN * 60.0


def _boot_probe_re(acct: str):
    a = re.escape(acct)
    # Only the 'recorded' form: app.py also prints "[BOOT_SKIP] <acct> failed too while a skip was in
    # force - not an account problem; skip list CLEARED", which says the failure is NOT the account's.
    return re.compile(rf"\[BOOT_SKIP\] {a} \(Worker 1\) recorded|(?<![\w-]){a} failed the boot login probe")


def recent_boot_probe_fail(acct: str, now: float, runs: Path | None = None) -> bool:
    return boot_probe_fail_ts(acct, now, runs) is not None


def boot_probe_fail_ts(acct: str, now: float, runs: Path | None = None):
    """The run-log start time (epoch) when the newest logs/runs/run_YYYYMMDD_HHMMSS.log is within RECENT_MIN of `now` and
    holds a '[BOOT_SKIP] <acct> (Worker 1) recorded' or '<acct> failed the boot login probe' line."""
    runs = RUNS if runs is None else runs
    best = None
    for p in runs.glob("run_*.log"):
        m = re.fullmatch(r"run_(\d{8})_(\d{6})\.log", p.name)
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
        except ValueError:
            continue
        if best is None or ts > best[0]:
            best = (ts, p)
    if best is None or not _recent(best[0], now):
        return None
    rx = _boot_probe_re(acct)
    with open(best[1], encoding="utf-8", errors="replace") as f:
        return best[0] if any(rx.search(ln) for ln in f) else None


def profile_guest_source(acct: str, now: float):
    """'relogin-label' / 'boot-probe' / None. Each read is guarded: a missing or garbled log can
    never raise out of the decision (it just contributes no signal). A signal is VOID when a NEWER
    (by timestamp) relogin.log [RESULT] line for this exact account reports a success without the
    GUEST label (C-1019 case C: a 15 min old boot-probe line outlived a later 'primary: LOGGED IN')."""
    cands = []          # [(source, signal epoch)]
    try:
        r = newest_relogin_result(acct)
        if r and _recent(r[0], now) and GUEST_LABEL in r[1]:
            cands.append(("relogin-label", r[0]))
    except Exception as e:
        log(f"[LOGIN] profile-signal read failed: {e!r}")
    try:
        bts = boot_probe_fail_ts(acct, now)
        if bts is not None:
            cands.append(("boot-probe", bts))
    except Exception as e:
        log(f"[LOGIN] profile-signal read failed: {e!r}")
    if not cands:
        return None
    ok_ts = None
    try:
        ok_ts = newest_success_ts(acct)
    except Exception as e:
        log(f"[LOGIN] profile-signal read failed: {e!r}")
    for src, ts in cands:
        if ok_ts is not None and ok_ts > ts:
            log(f"[LOGIN] {acct}: {src} signal void -- newer relogin.log success at "
                f"{datetime.fromtimestamp(ok_ts).isoformat(timespec='seconds')}")
            continue
        return src
    return None


def needs_login(now: float) -> list:
    """[(acct, jar path, why)] of accounts that need the scripted forced login. Flag off = the jar
    file alone, exactly as before; flag on = the jar OR a fresh profile-guest signal."""
    out = []
    for a, p in accounts():
        nl, why = jar_state(p, now)
        if nl:
            out.append((a, p, why))
            continue
        if not profile_signals_on():
            continue
        try:
            src = profile_guest_source(a, now)
        except Exception as e:
            log(f"[LOGIN] profile-signal read failed: {e!r}")
            src = None
        if src:
            msg = f"profile guest per {src} (jar: {why})"
            log(f"[LOGIN] {a}: {msg}")
            out.append((a, p, msg))
    return out


# ── the steps; `run` is injectable so the offline test never launches anything ──

def default_run(cmd: list, env_extra: dict | None = None, timeout: float = 900) -> tuple:
    env = dict(os.environ)
    env.update(env_extra or {})
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # The scheduled task runs under pythonw: give each helper a hidden console instead of
    # flashing a window (bot_ctl start gives the wrapper its own new console; since 10-23 a direct cmd.exe launch).
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, creationflags=flags)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        return 124, f"timeout after {timeout:.0f}s: {e}"
    except Exception as e:   # never let one step kill the night
        return 1, f"{type(e).__name__}: {e}"


def bot_status(run) -> dict:
    rc, out = run([python_exe(), "tools/ops/bot_ctl.py", "status", "--json"], timeout=60)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except Exception:
        return {"running": None, "error": out[-300:]}


def newest_run_log(after: float = 0.0):
    try:
        logs = [p for p in RUNS.glob("run_*.log") if p.stat().st_mtime >= after]
    except OSError:
        return None
    return max(logs, key=lambda p: p.stat().st_mtime) if logs else None


def wait_for_run_log(t_start: float, sleep=None, clock=None, base_s: float = 600.0,
                     hard_s: float = 1800.0, poll_s: float = 15.0):
    """Newest run log opened after t_start, or None. Waits base_s; past that it keeps waiting ONLY while the
    wrapper log's newest line is a pre-launch step newer than t_start (boot_check.wrapper_last_ts: sign-out,
    the FX-1210 member gate, account login, readiness -- the gate can legitimately hold app.py ~24 min), and
    never past hard_s in total. No wrapper activity = the old 10 min behaviour."""
    try:
        from tools.predrop.boot_check import wrapper_last_ts
    except Exception:
        wrapper_last_ts = None
    i = 0
    while True:
        lg = newest_run_log(after=t_start - 5)
        if lg:
            return lg
        # elapsed = the larger of the wall clock and the polls made (bounded even when sleep is stubbed)
        waited = max((clock or time.time)() - t_start, i * poll_s)
        i += 1
        if waited >= hard_s:
            return None
        if waited >= base_s:
            try:
                w = wrapper_last_ts(ROOT) if wrapper_last_ts else None
            except Exception:
                w = None
            if w is None or w < t_start - 5:
                return None
        (sleep or time.sleep)(poll_s)


def boot_verdict(run, log_path, follow: bool = False, deadline: int = 720) -> str:
    cmd = [python_exe(), "tools/predrop/boot_check.py", "--json", "--log", str(log_path)]
    if follow:
        cmd += ["--follow", "--deadline", str(deadline)]
    rc, out = run(cmd, timeout=deadline + 120 if follow else 120)
    if rc != 0 and rowlog_on():
        _log_boot_rows({1: "RED"}.get(rc, "PENDING"), out)
    return {0: "GREEN", 1: "RED"}.get(rc, "PENDING")


def _log_boot_rows(verdict: str, out) -> None:
    """ENSURE_ARMED_ROWLOG: one '[BOOTROWS]' line naming the boot_check rows behind a non-GREEN verdict.
    Never raises, never changes anything the caller sees."""
    try:
        try:
            res = _last_json_object(out)    # `--follow` prints one indented JSON object per poll: the last one is the verdict
            rows = res["rows"]
            if not isinstance(rows, list):
                raise ValueError("rows")
            fails = [str(r.get("id")) for r in rows if r.get("status") == "FAIL"]
            warns = sum(1 for r in rows if r.get("status") == "WARN")
            marker_ids = _boot_marker_ids()
            seen = [r for r in rows if r.get("id") in marker_ids]
            ok = sum(1 for r in seen if r.get("status") == "OK")
            log(f"[BOOTROWS] {verdict} fails={fails} warns={warns} buy_markers={ok}/{len(marker_ids)}")
        except Exception:
            log(f"[BOOTROWS] {verdict} (boot_check output unparsable)")
    except Exception:
        pass


def _last_json_object(out) -> dict:
    """The last top-level JSON object in `out` (boot_check --json, possibly several back to back). Raises
    ValueError when there is none."""
    dec, i, last, text = json.JSONDecoder(), 0, None, str(out)
    while True:
        i = text.find("{", i)
        if i < 0:
            break
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            last = obj
        i = end
    if last is None:
        raise ValueError("no JSON object")
    return last


def _boot_marker_ids() -> list:
    """The ordered buy-path marker ids of tools/predrop/boot_check.py (MARKERS), read from the file."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_ea_boot_check", str(Path(__file__).resolve().parents[2] / "tools" / "predrop" / "boot_check.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return [m[0] for m in mod.MARKERS]


def _force_logins_legacy(run, need: list, state: dict, gap_h: float, dry: bool, now: float) -> dict:
    """The pre-1019 cap, byte-for-byte (flag OFF): the caller's in-memory stamps, a swallowed save."""
    res = {}
    last = state.setdefault("last_forced_login", {})
    for acct, path, why in need:
        blk = px_block(load_json(STATE, {}), acct, now)
        if blk:
            res[acct] = f"skipped: {blk}"
            log(f"[LOGIN] {acct}: {blk}")
            continue
        prev = float(last.get(acct) or 0)
        if now - prev < gap_h * 3600:
            res[acct] = f"skipped: forced login {((now - prev) / 3600):.1f} h ago (< {gap_h:g} h)"
            log(f"[LOGIN] {acct}: {why} -- {res[acct]}")
            continue
        if dry:
            res[acct] = "dry-run: would force-login"
            log(f"[LOGIN] {acct}: {why} -- dry run, not logging in")
            continue
        log(f"[LOGIN] {acct}: {why} -- scripted forced login (home IP, engine UA)")
        last[acct] = now
        save_state_preserving(state)
        rc, out = run([python_exe(), "relogin_one.py", acct, "--force"], env_extra=LOGIN_ENV, timeout=600)
        ok, after = jar_state(path)
        if why.startswith("profile guest per"):
            ok = rc != 0    # the jar already read member; only the login's own exit code says if it worked
        res[acct] = ("LOGGED IN" if not ok else "STILL NOT LOGGED IN") + f" (rc={rc}; jar: {after})"
        log(f"[LOGIN] {acct}: {res[acct]}")
    return res


def force_logins(run, need: list, state: dict, gap_h: float, dry: bool, now: float) -> dict:
    """One scripted forced login per account that needs one, rate-limited. Returns
    {acct: outcome}. Re-reads the jar after each login.

    Flag OFF (ENSURE_ARMED_PROFILE_SIGNALS unset / != "1"): the pre-1019 cap, unchanged.
    Flag ON: the 6 h cap fails CLOSED (C-1019): the state file is RE-READ right before every decision
    (another process -- the wrapper's exit-87 call, a second scheduled run -- may have stamped meanwhile;
    the caller's in-memory copy is stale), a login outside ensure_armed (relogin.log 'attempt 1/3' inside
    the gap) counts, an unreadable / corrupt state file means NO login, and the stamp is written (merged,
    under a lock, refusing when a younger stamp for the account is already in the file, then read back)
    BEFORE the login launches -- if it cannot be persisted, no login."""
    if not profile_signals_on():
        return _force_logins_legacy(run, need, state, gap_h, dry, now)
    res = {}
    last = state.get("last_forced_login") if isinstance(state, dict) else None
    if not isinstance(last, dict):
        last = {}
    for acct, path, why in need:
        cur, ok = load_state_strict(STATE)
        if not ok:
            res[acct] = "skipped: state unreadable"
            log(f"[LOGIN] {acct}: skipped, state unreadable ({why})")
            continue
        blk = px_block(cur, acct, now)
        if blk:
            res[acct] = f"skipped: {blk}"
            log(f"[LOGIN] {acct}: {blk}")
            continue
        prev, src = effective_prev(acct, [last, _stamps(cur)], now, gap_h)
        if now - prev < gap_h * 3600:
            res[acct] = f"skipped: forced login {((now - prev) / 3600):.1f} h ago (< {gap_h:g} h)"
            if src != "stamp":
                res[acct] += f" ({src})"
            log(f"[LOGIN] {acct}: {why} -- {res[acct]}")
            continue
        if dry:
            res[acct] = "dry-run: would force-login"
            log(f"[LOGIN] {acct}: {why} -- dry run, not logging in")
            continue
        pst = persist_stamp(acct, now, gap_h)
        if pst == "blocked":
            res[acct] = "skipped: forced login stamped by another process just now"
            log(f"[LOGIN] {acct}: {why} -- {res[acct]}")
            continue
        if pst != "ok":
            res[acct] = "skipped: stamp not persisted"
            log(f"[LOGIN] {acct}: skipped, stamp not persisted (state file unwritable) -- no forced login ({why})")
            continue
        last[acct] = now
        log(f"[LOGIN] {acct}: {why} -- scripted forced login (home IP, engine UA)")
        rc, out = run([python_exe(), "relogin_one.py", acct, "--force"], env_extra=LOGIN_ENV, timeout=600)
        ok, after = jar_state(path)
        if why.startswith("profile guest per"):
            ok = rc != 0    # the jar already read member; only the login's own exit code says if it worked
        res[acct] = ("LOGGED IN" if not ok else "STILL NOT LOGGED IN") + f" (rc={rc}; jar: {after})"
        log(f"[LOGIN] {acct}: {res[acct]}")
    return res


def in_drop_band(now: float) -> bool:
    """00:00-06:00 host time (CT): never restart a GREEN bot in here for age or a login."""
    return 0 <= datetime.fromtimestamp(now).hour < 6


def _require_writable(eligible: list) -> list:
    """Flag on: an eligible forced login needs a persistable stamp BEFORE evening() may stop a running bot
    for it. Not writable -> no eligible accounts (no stop, no login), one log line."""
    if eligible and not state_stamp_writable():
        log("[LOGIN] state/ensure_armed.json not writable -- not restarting for a forced login")
        return []
    return eligible


def evening(args, run=default_run, now=None) -> int:
    now = time.time() if now is None else now
    t0 = time.time()
    strict = profile_signals_on()
    if strict:
        state, state_ok = load_state_strict(STATE)
        if not state_ok:
            log("[LOGIN] state/ensure_armed.json unreadable or corrupt -- no forced login this run")
    else:
        state, state_ok = load_json(STATE, {}), True      # flag off: the pre-1019 lenient read
    result = {"mode": "evening", "at": datetime.fromtimestamp(now).isoformat(timespec="seconds")}
    st = bot_status(run)
    result["status_before"] = st
    if status_failclosed_on() and st.get("running") is None:
        try:
            tail = str(st.get("error") or "")[-200:].replace("\n", " ")
        except Exception:
            tail = ""
        log(f"[STATUS] bot_ctl status failed -- not touching the bot or any login this run: {tail}")
        result["action"] = "status-unknown"
        save_json(LAST, result)
        return 1
    need = needs_login(now)
    result["need_login"] = {a: why for a, _, why in need}
    if strict:
        last = _stamps(state)
        eligible = ([n for n in need
                     if now - effective_prev(n[0], [last], now, args.login_gap_h)[0] >= args.login_gap_h * 3600]
                    if state_ok else [])
        eligible = _require_writable(eligible)
    else:
        last = state.get("last_forced_login", {})
        eligible = [n for n in need if now - float(last.get(n[0]) or 0) >= args.login_gap_h * 3600]
    band = in_drop_band(now)
    running = bool(st.get("running"))
    age = st.get("age_h")
    if running:
        lg = newest_run_log()
        verdict = boot_verdict(run, lg) if lg else "PENDING"
        if verdict == "PENDING" and lg:      # a boot in progress: let it finish, never restart it
            verdict = boot_verdict(run, lg, follow=True)
            if strict:
                # The follow can take ~12 min: another process (the wrapper's exit-87 call) may have
                # forced / fixed an account meanwhile. Decide from FRESH facts, never the pre-follow ones.
                now2 = now + (time.time() - t0)
                state, state_ok = load_state_strict(STATE)
                if not state_ok:
                    log("[LOGIN] state/ensure_armed.json unreadable or corrupt after the boot follow -- no forced login this run")
                need = needs_login(now2)
                result["need_login"] = {a: why for a, _, why in need}
                last = _stamps(state)
                eligible = ([n for n in need
                             if now2 - effective_prev(n[0], [last], now2, args.login_gap_h)[0] >= args.login_gap_h * 3600]
                            if state_ok else [])
                eligible = _require_writable(eligible)
        result["verdict_before"] = verdict
        reasons = []
        if verdict != "GREEN":
            reasons.append(f"newest run is {verdict}")
        if not band and (age or 0) >= args.max_age_h:
            reasons.append(f"up {age} h (>= {args.max_age_h:g} h; the <24 h rule)")
        if not band and eligible:
            reasons.append(f"accounts need a login: {[a for a, _, _ in eligible]}")
        if not reasons:
            note = (f"; NOT restarting for {sorted(result['need_login'])} "
                    f"({'inside the 00-06 drop band' if band else 'forced login rate-limited'})"
                    if need else "")
            log(f"[OK] bot up {age} h, newest run GREEN{note}")
            result["action"] = "none"
            save_json(LAST, result)
            return 0
        log(f"[RESTART] bot up {age} h: " + "; ".join(reasons))
    else:
        log(f"[START] bot not running (need login: {sorted(result['need_login']) or 'none'})")
    if args.dry_run:
        log("[DRY] would stop (if running), force-login the accounts above, start, follow boot_check")
        result["action"] = "dry-run"
        save_json(LAST, result)
        return 0
    if running:
        rc, out = run([python_exe(), "tools/ops/bot_ctl.py", "stop"], timeout=180)
        log(f"[STOP] bot_ctl stop rc={rc}")
        if rc != 0:
            result["action"] = "stop-failed"
            save_json(LAST, result)
            return 1
    if need:
        result["logins"] = force_logins(run, need, state, args.login_gap_h, False,
                                       (now + max(0.0, time.time() - t0)) if strict else now)
        if not strict:
            save_state_preserving(state)      # flag off: the pre-1019 whole-file save, minus erasing unknown keys
    t_start = time.time()
    rc, out = run([python_exe(), "tools/ops/bot_ctl.py", "start"], timeout=180)
    log(f"[START] bot_ctl start rc={rc}")
    if rc != 0:
        result["action"] = "start-failed"
        save_json(LAST, result)
        return 1
    lg = wait_for_run_log(t_start)
    if not lg:
        log("[BOOT] no new run log within the wait -- RED")
        result.update(action="started", verdict="RED (no run log)")
        save_json(LAST, result)
        return 1
    verdict = boot_verdict(run, lg, follow=True)
    log(f"[BOOT] {lg.name}: boot_check {verdict}")
    result.update(action="started", run_log=lg.name, verdict=verdict)
    save_json(LAST, result)
    return 0 if verdict == "GREEN" else 1


def exit87(args, run=default_run, now=None) -> int:
    now = time.time() if now is None else now
    state = load_json(STATE, {})
    need = needs_login(now)
    result = {"mode": "exit87", "at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
              "need_login": {a: why for a, _, why in need}}
    if not need:
        log("[EXIT87] every jar holds a member or re-mintable session -- nothing to force "
            "(the wrapper's relogin pass runs next)")
    else:
        result["logins"] = force_logins(run, need, state, args.login_gap_h, args.dry_run, now)
    save_json(LAST, result)
    return 0


def disabled_now(now=None) -> tuple:
    """(disabled, note). The opt-out file state/ensure_armed.disable keeps the bot down:
    empty / any text = until the file is removed (as before); a first line
    'until YYYY-MM-DDTHH:MM' (local time) = only until then -- after that the file is
    deleted and the run proceeds, so a one-night opt-out cannot outlive the night it
    was meant for (2026-10-15: bot stopped overnight, the 23:15 run must still start it)."""
    now = time.time() if now is None else now
    if not DISABLE.exists():
        return False, ""
    try:
        txt = DISABLE.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        txt = ""
    m = re.match(r"until\s+(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})", txt)
    if not m:
        return True, "disable file present (no expiry)"
    try:
        until = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:{m.group(3)}").timestamp()
    except ValueError:
        return True, f"disable file present (unreadable expiry {txt[:40]!r})"
    if now >= until:
        try:
            DISABLE.unlink()
        except Exception:
            pass
        return False, f"disable file expired ({m.group(1)} {m.group(2)}:{m.group(3)}) -- removed"
    return True, f"disabled until {m.group(1)} {m.group(2)}:{m.group(3)}"


def main(argv=None, run=default_run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mode", choices=("evening", "exit87"), default="evening")
    ap.add_argument("--max-age-h", type=float, default=20.0)
    ap.add_argument("--login-gap-h", type=float, default=6.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    log_flags()
    _dis, _note = disabled_now()
    if _dis:
        log(f"[DISABLED] {DISABLE}: {_note} -- not touching the bot")
        return 2
    if _note:
        log(f"[ENABLED] {_note}")
    try:
        return exit87(a, run=run) if a.mode == "exit87" else evening(a, run=run)
    except Exception as e:   # a scheduled task must leave a trace, never a silent death
        log(f"[ERROR] {type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    log_flags()      # first line of every scripted run, before the home-IP record (C-1019 D)
    # 2026-10-16 (C-1016-06): record the home public IP on every scheduled run (full IP only in
    # the gitignored state/home_ip_history.log; masked here). Script runs only - tests import main().
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import home_ip as _home_ip
        log(_home_ip.record("ensure_armed"))
    except Exception as _e:
        try:
            log(f"[HOME_IP] skipped ({type(_e).__name__})")
        except Exception:
            pass
    sys.exit(main())
