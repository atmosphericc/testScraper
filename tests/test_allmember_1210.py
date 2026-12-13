#!/usr/bin/env python3
"""Offline test for FX-1210-ALLMEMBER (2026-12-10): tools/ops/all_members.py, relogin_one.py's
code/PX classifier + RELOGIN_MAX_ATTEMPTS / RELOGIN_NO_TYPED_LOGIN, the bat's gate wiring and
boot_check's all_members row. Every subprocess is faked: nothing launches, nothing logs in,
nothing touches Target. All state lives in a temp dir.

    python tests/test_allmember_1210.py
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools" / "ops"))
for _k in ("TARGET_START_ALL_MEMBERS", "TARGET_BOOT_SKIP_FAILED_W1", "ENSURE_ARMED_PROFILE_SIGNALS",
           "TARGET_ALLMEMBER_CLEAR_SKIP", "TARGET_ALLMEMBER_MAX_ATTEMPTS", "TARGET_ALLMEMBER_CAP_PER_6H"):
    os.environ.pop(_k, None)
import ensure_armed as EA  # noqa: E402
import all_members as AM  # noqa: E402

PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + ("" if cond else f"  {detail}"))


def jwt(sut):
    body = base64.urlsafe_b64encode(json.dumps({"sut": sut, "sub": "x", "eid": "e"}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def jar(path, kind):
    cks = [{"name": "login-session", "value": "v", "domain": ".target.com", "expires": time.time() + 86400 * 20}]
    if kind == "member":
        cks += [{"name": "accessToken", "value": jwt("R"), "domain": ".target.com"},
                {"name": "idToken", "value": jwt("R"), "domain": ".target.com"}]
    elif kind == "guest":
        cks += [{"name": "accessToken", "value": jwt("G"), "domain": ".target.com"},
                {"name": "idToken", "value": jwt("G"), "domain": ".target.com"}]
    elif kind == "expired":
        cks = [{"name": "login-session", "value": "v", "domain": ".target.com", "expires": time.time() - 86400}]
    if kind != "missing":
        Path(path).write_text(json.dumps({"cookies": cks}), encoding="utf-8")


class Env:
    """A temp repo: config + jars + state, with the modules' path globals pointed at it."""

    def __init__(self, kinds=("member", "member", "member"), password=True):
        self.d = Path(tempfile.mkdtemp(prefix="allm_"))
        (self.d / "config").mkdir()
        (self.d / "logs").mkdir()
        (self.d / "state").mkdir()
        names = ["primary", "business", "alt-1"]
        files = ["target.json", "target-2.json", "target-3.json"]
        accts = [{"account_id": n, "username": f"{n}@example.invalid", "password": "pw" if password else "REPLACE_ME",
                  "session_path": f, "enabled": True} for n, f in zip(names, files)]
        (self.d / "config" / "target_accounts.json").write_text(json.dumps({"accounts": accts}), encoding="utf-8")
        for f, k in zip(files, kinds):
            jar(self.d / f, k)
        self.names, self.files = names, files
        EA.ROOT, EA.STATE, EA.LOG = self.d, self.d / "state" / "ensure_armed.json", self.d / "logs" / "ensure_armed.log"
        AM.ROOT, AM.RELOGIN_LOG = self.d, self.d / "logs" / "relogin.log"
        AM.SNAP_DIR, AM.SKIP_FILE = self.d / "state" / "snap", self.d / "state" / "boot_skip_accounts.json"
        AM.CONFIG = self.d / "config" / "target_accounts.json"

    def jar(self, name):
        return self.d / self.files[self.names.index(name)]


class Fake:
    """Scripted `relogin_one.py <acct> --force`: outcomes[acct] is a list of 'ok' | 'fail' | 'code' | 'px' | 'corrupt'."""

    def __init__(self, env, outcomes):
        self.env, self.outcomes, self.calls = env, {k: list(v) for k, v in outcomes.items()}, []

    def __call__(self, cmd, env_extra=None, timeout=900):
        acct = cmd[2]
        self.calls.append((acct, " ".join(map(str, cmd)), dict(env_extra or {})))
        self.timeouts = getattr(self, "timeouts", []) + [timeout]
        if getattr(self, "tick", None):
            self.tick()
        o = (self.outcomes.get(acct) or ["fail"]).pop(0)
        if o == "ok":
            jar(self.env.jar(acct), "member")
            return 0, "[RESULT] LOGGED IN"
        if o == "code":
            return 4, "[LOGIN] FAILKIND post-password=needs_code"
        if o == "px":
            return 5, "[LOGIN] FAILKIND post-password=px_wall"
        if o == "untyped":
            return 1, ("[LOGIN] username field NOT found\n"
                       f"[RESULT] {acct}: FX-1210 actual typed attempts=0 username_typed=0 kind=stall")
        if o == "untyped_px":
            return 5, (f"[LOGIN] FAILKIND username-missing=px_wall\n"
                       f"[RESULT] {acct}: FX-1210 actual typed attempts=0 username_typed=0 kind=px_wall")
        if o == "email_only":      # typed the email, the password step was never reached
            return 1, (f"[RESULT] {acct}: FX-1210 actual typed attempts=0 username_typed=1 kind=stall")
        if o == "old_fx0":         # pre-12-13 style line without username_typed=, K=0
            return 1, (f"[RESULT] {acct}: FX-1210 actual typed attempts=0 kind=stall")
        if o == "corrupt":
            self.env.jar(acct).write_text("{not json", encoding="utf-8")
            return 1, "boom"
        return 1, "NOT logged in"


def run_repair(env, fake, now=None, **kw):
    sleeps = []
    msgs = []
    v = AM.repair(env.d, now or time.time(), run=fake, sleep=lambda s: sleeps.append(s), emit=msgs.append, **kw)
    return v, sleeps, msgs


def main():
    # ---- mode flag ----------------------------------------------------------------------------
    check("mode_unset_off", AM.mode() == "off")
    for val, want in (("warn", "warn"), ("require", "require"), ("0", "off"), ("1", "off"), (" warn", "off"), ("WARN", "off")):
        os.environ["TARGET_START_ALL_MEMBERS"] = val
        check(f"mode_{val!r}", AM.mode() == want, AM.mode())
    os.environ.pop("TARGET_START_ALL_MEMBERS")

    # ---- classification (reuses ensure_armed.jar_state; one fixture per state) -----------------
    e = Env(("member", "guest", "expired"))
    c = AM.classify(e.d, time.time(), use_profile=False)
    check("classify_member", c["primary"]["verdict"] == "member", c["primary"])
    check("classify_guest_jar", c["business"]["verdict"] == "guest" and "guest token" in c["business"]["why"], c["business"])
    check("classify_expired", c["alt-1"]["verdict"] == "guest" and "expired" in c["alt-1"]["why"], c["alt-1"])
    e = Env(("missing", "member", "member"))
    check("classify_missing_jar", AM.classify(e.d, time.time())["primary"]["verdict"] == "guest")
    # a GUEST session that /account would pass is exactly what jar_state catches
    check("same_rule_as_ensure_armed", all(
        (AM.classify(e.d, time.time())[a]["verdict"] == "member") == (not EA.jar_state(p)[0]) for a, p in EA.accounts(e.d)))

    # boot-skip entry = live profile signed out (only with TARGET_BOOT_SKIP_FAILED_W1=1; TTL honoured)
    e = Env()
    AM.SKIP_FILE.write_text(json.dumps({"accounts": {"primary": {"ts": time.time() - 60}, "alt-1": {"ts": time.time() - 99 * 3600}}}))
    check("skip_ignored_when_flag_off", AM.classify(e.d)["primary"]["verdict"] == "member")
    os.environ["TARGET_BOOT_SKIP_FAILED_W1"] = "1"
    c = AM.classify(e.d)
    check("skip_entry_makes_guest", c["primary"]["verdict"] == "guest" and "boot-skip" in c["primary"]["why"], c["primary"])
    check("skip_entry_expires", c["alt-1"]["verdict"] == "member", c["alt-1"])
    check("skip_entry_other_acct_untouched", c["business"]["verdict"] == "member")

    # ---- summary line ---------------------------------------------------------------------------
    s = AM.summary_line({"primary": "member", "business": "member", "alt-1": "member"})
    check("summary_all", s == "[ALLMEMBER] members=3/3 primary=member business=member alt-1=member", s)
    s = AM.summary_line({"primary": "member", "business": "needs_code", "alt-1": "skipped_no_password"})
    check("summary_mixed", s == "[ALLMEMBER] members=1/3 primary=member business=needs_code alt-1=skipped_no_password", s)
    check("summary_boot_tag", AM.summary_line({"primary": "guest"}, tag="ALLMEMBER_BOOT").startswith("[ALLMEMBER_BOOT] members=0/1 primary=guest"))
    os.environ.pop("TARGET_BOOT_SKIP_FAILED_W1")

    # ---- repair: members are never touched -------------------------------------------------------
    e = Env()
    f = Fake(e, {})
    v, _, _ = run_repair(e, f)
    check("all_members_no_login", f.calls == [] and set(v.values()) == {"member"}, (f.calls, v))

    # ---- one guest, first forced login works -----------------------------------------------------
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["ok"]})
    t0 = time.time()
    v, sleeps, msgs = run_repair(e, f)
    check("repair_logs_in_only_the_guest", [c[0] for c in f.calls] == ["business"], f.calls)
    check("repair_verdict_member_from_jar", v == {"primary": "member", "business": "member", "alt-1": "member"}, v)
    env_used = f.calls[0][2]
    check("repair_uses_hand_login_env", all(env_used.get(k) == val for k, val in EA.LOGIN_ENV.items()), env_used)
    check("repair_one_typed_login_per_call", env_used.get("RELOGIN_MAX_ATTEMPTS") == "1" and env_used.get("TARGET_LOGIN_CLASSIFY") == "1", env_used)
    check("repair_cmd_is_force_single_account", f.calls[0][1].endswith("relogin_one.py business --force"), f.calls[0][1])
    st, ok = EA.load_state_strict(EA.STATE)
    check("repair_stamp_shared_with_ensure_armed", ok and EA._stamps(st).get("business", 0) >= t0 - 1
          and len(st[AM.ATTEMPTS_KEY]["business"]) == 1, st)
    check("repair_no_sleep_when_first_try_works", sleeps == [], sleeps)

    # ---- failing account: exactly 2 attempts, spaced, then capped ---------------------------------
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["fail", "fail", "fail"]})
    v, sleeps, msgs = run_repair(e, f)
    check("fail_two_attempts_only", len(f.calls) == 2, f.calls)
    check("fail_spaced_delay", sleeps == [120.0], sleeps)
    check("fail_verdict_login_failed", v["business"] == "login_failed" and v["primary"] == "member", v)
    f2 = Fake(e, {"business": ["ok"]})
    v2, _, msgs2 = run_repair(e, f2)
    check("cap_6h_blocks_next_pass", f2.calls == [] and v2["business"] == "login_failed"
          and any("cap reached" in m for m in msgs2), (f2.calls, msgs2))
    # a pass 6.1 h later is allowed again
    v3, _, _ = run_repair(e, Fake(e, {"business": ["ok"]}), now=time.time() + 6.1 * 3600)
    check("cap_window_expires", v3["business"] == "member", v3)

    # ---- the cap is shared with ensure_armed's last_forced_login stamp ----------------------------
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {"last_forced_login": {"business": time.time() - 3600}})
    f = Fake(e, {"business": ["fail", "fail"]})
    v, _, msgs = run_repair(e, f)
    check("ensure_armed_stamp_counts_as_one", len(f.calls) == 1 and v["business"] == "login_failed", (f.calls, msgs))
    st, _ = EA.load_state_strict(EA.STATE)
    check("repair_keeps_other_state_keys", isinstance(st.get("last_forced_login"), dict))

    # ---- code prompt / PX wall: never retried ------------------------------------------------------
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["code", "ok"]})
    v, sleeps, msgs = run_repair(e, f)
    check("needs_code_one_attempt", len(f.calls) == 1 and v["business"] == "needs_code" and sleeps == [], (f.calls, v))
    check("needs_code_line", any("business=needs_code" in m for m in msgs), msgs)
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("needs_code_not_retried_next_pass", f.calls == [] and v["business"] == "needs_code", (f.calls, v))
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["px", "ok"]})
    v, _, _ = run_repair(e, f)
    check("px_wall_one_attempt", len(f.calls) == 1 and v["business"] == "px_wall", (f.calls, v))

    # ---- no password / unreadable state: no login ---------------------------------------------------
    e = Env(("member", "guest", "member"), password=False)
    f = Fake(e, {"business": ["ok"]})
    v, _, _ = run_repair(e, f)
    check("no_password_no_login", f.calls == [] and v["business"] == "skipped_no_password", (f.calls, v))
    e = Env(("member", "guest", "member"))
    EA.STATE.write_text("{corrupt", encoding="utf-8")
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("corrupt_state_fails_closed", f.calls == [] and v["business"] == "login_failed", (f.calls, v))
    EA.STATE.unlink()

    # ---- jar snapshot / restore ----------------------------------------------------------------------
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["corrupt", "fail"]})
    v, _, msgs = run_repair(e, f)
    try:
        json.loads(e.jar("business").read_text(encoding="utf-8"))
        restored = True
    except Exception:
        restored = False
    check("failed_attempt_restores_unreadable_jar", restored and any("jar restored" in m for m in msgs), msgs)

    # ---- skip clear (flag-gated; verified login only) -------------------------------------------------
    os.environ["TARGET_BOOT_SKIP_FAILED_W1"] = "1"
    for flag, want_left in (("0", True), ("1", False)):
        e = Env()
        AM.SKIP_FILE.write_text(json.dumps({"accounts": {"primary": {"ts": time.time() - 60}, "business": {"ts": time.time() - 30}}}))
        os.environ["TARGET_ALLMEMBER_CLEAR_SKIP"] = flag
        f = Fake(e, {"primary": ["ok"]})
        v, _, _ = run_repair(e, f)
        left = json.loads(AM.SKIP_FILE.read_text())["accounts"]
        check(f"skip_clear_flag_{flag}", ("primary" in left) == want_left and "business" in left and v["primary"] == "member", (left, v))
    e = Env()
    AM.SKIP_FILE.write_text(json.dumps({"accounts": {"primary": {"ts": time.time() - 60}}}))
    f = Fake(e, {"primary": ["fail", "fail"]})
    run_repair(e, f)
    check("skip_kept_when_login_fails", "primary" in json.loads(AM.SKIP_FILE.read_text())["accounts"])
    os.environ.pop("TARGET_ALLMEMBER_CLEAR_SKIP")
    os.environ.pop("TARGET_BOOT_SKIP_FAILED_W1")

    # ---- main(): exit codes, lines, banner -------------------------------------------------------------
    e = Env(("member", "guest", "member"))
    rl = e.d / "wrapper.log"
    check("main_off_is_noop", AM.main(["--phase", "start"], run=Fake(e, {})) == 0)
    os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
    f = Fake(e, {"business": ["fail", "fail"]})
    rc = AM.main(["--phase", "start", "--runlog", str(rl)], run=f, sleep=lambda s: None)
    check("main_not_all_exit_20", rc == AM.RC_NOT_ALL == 20, rc)
    rlog = AM.RELOGIN_LOG.read_text(encoding="utf-8")
    check("main_summary_in_relogin_log", "[ALLMEMBER] members=2/3 primary=member business=login_failed alt-1=member phase=start mode=warn" in rlog, rlog[-300:])
    wlog = rl.read_text(encoding="utf-8")
    check("main_summary_in_wrapper_log", "[ALLMEMBER] members=2/3" in wlog, wlog[-300:])
    check("main_banner_has_exact_manual_command", "python relogin_one.py business --manual --force" in wlog, wlog[-600:])
    e = Env()
    check("main_all_member_exit_0", AM.main(["--phase", "start"], run=Fake(e, {})) == 0)
    os.environ["TARGET_START_ALL_MEMBERS"] = "require"
    e = Env(("member", "guest", "member"))
    f = Fake(e, {})
    rc = AM.main(["--phase", "recheck"], run=f)
    check("recheck_never_logs_in", f.calls == [] and rc == 20)
    jar(e.jar("business"), "member")
    check("recheck_released_by_hand_login", AM.main(["--phase", "recheck"], run=f) == 0)
    check("banner_require_text", "holds the launch" in AM.banner({"primary": "guest"}, "require")
          and "launching now" in AM.banner({"primary": "guest"}, "warn") and AM.banner({"primary": "member"}, "warn") == "")
    check("banner_code_hint", "verification code" in AM.banner({"business": "needs_code"}, "warn"))
    os.environ.pop("TARGET_START_ALL_MEMBERS")

    # ---- boot line (app.py) + boot_check row -------------------------------------------------------------
    e = Env(("member", "guest", "member"))
    bl = AM.boot_line(e.d)
    check("boot_line_format", bl == "[ALLMEMBER_BOOT] members=2/3 primary=member business=guest alt-1=member", bl)
    import tools.predrop.boot_check as bc
    now = time.time()
    res = bc.analyze_log(bl + "\n", now - 400, now, [], ["primary", "business", "alt-1"], {})
    rows = {r["id"]: r for r in res["rows"]}
    check("boot_check_row_warn_not_fail", rows.get("all_members", {}).get("status") == "WARN", rows.get("all_members"))
    check("boot_check_never_red_from_row", bc.verdict([r for r in res["rows"] if r["id"] == "all_members"]) == "GREEN")
    res = bc.analyze_log("[ALLMEMBER_BOOT] members=3/3 primary=member business=member alt-1=member\n", now - 400, now, [], ["primary"], {})
    check("boot_check_row_ok", {r["id"]: r for r in res["rows"]}.get("all_members", {}).get("status") == "OK")
    res = bc.analyze_log("nothing\n", now - 400, now, [], ["primary"], {})
    check("boot_check_no_line_no_row", "all_members" not in {r["id"] for r in res["rows"]})

    # ---- relogin_one: classifier, attempt cap, exit codes ------------------------------------------------------
    import relogin_one as R
    check("cls_code", R._classify_info({"text": "Enter the 6-digit code we sent to your email"}) == "needs_code")
    check("cls_code_otp_input", R._classify_info({"text": "hi", "otp": True}) == "needs_code")
    check("cls_px_flag", R._classify_info({"text": "x", "px": True}) == "px_wall")
    check("cls_px_text", R._classify_info({"text": "Press & Hold to confirm you are a human"}) == "px_wall")
    check("cls_plain_stall", R._classify_info({"text": "Something went wrong, try again"}) == "stall")
    check("cls_garbage_is_stall", R._classify_info(None) == "stall" and R._classify_info({"text": None}) == "stall")
    for val, want in (("1", 1), ("2", 2), ("9", 3), ("0", 1), ("x", 3)):
        os.environ["RELOGIN_MAX_ATTEMPTS"] = val
        check(f"relogin_max_attempts_{val}", R._max_attempts() == want, R._max_attempts())
    os.environ.pop("RELOGIN_MAX_ATTEMPTS")
    check("relogin_default_three", R._max_attempts() == 3)
    check("classify_default_off", not R._classify_on())
    src = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
    check("relogin_exit_codes_4_5", '{"needs_code": 4, "px_wall": 5}' in src)
    check("relogin_attempt_1_3_marker_kept", 'f"{acc_id}: attempt {attempt}/3"' in src)   # ensure_armed.external_login_ts greps it
    check("relogin_no_typed_login_guard", 'RELOGIN_NO_TYPED_LOGIN' in src and "not force" in src.split("RELOGIN_NO_TYPED_LOGIN", 1)[1][:200])

    # ---- the bat: wiring + flags (text only) ---------------------------------------------------------------------
    bat = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("bat_arms_warn", bat.count("set TARGET_START_ALL_MEMBERS=warn\n") == 1)
    check("bat_has_ids", "FX-1210-ALLMEMBER" in bat and "2026-12-10" in bat and "KILL: TARGET_START_ALL_MEMBERS=0" in bat)
    check("bat_documents_require", "=require" in bat and "TARGET_ALLMEMBER_REQUIRE_MAX_WAITS" in bat)
    i_gate = bat.index("all_members.py --phase start")
    i_all = bat.index('"%PYTHON%" relogin_one.py all')
    i_loop = bat.index("\n:loop")
    check("bat_gate_before_relogin_all_before_loop", i_gate < i_all < i_loop)
    check("bat_refresh_only_set_and_cleared", bat.count('set "RELOGIN_NO_TYPED_LOGIN=1"') == 2
          and bat.count('set "RELOGIN_NO_TYPED_LOGIN="') == 2)
    j87 = bat.index('if "%EXITCODE%"=="87"')
    b87 = bat[j87:bat.index("\n:done", j87)]
    check("bat_exit87_order_gate_legacy_all", "all_members.py --phase exit87" in b87
          and b87.index("all_members.py") < b87.index("ensure_armed.py --mode exit87") < b87.index("relogin_one.py all"))
    check("bat_require_wait_never_types_a_login", "--phase recheck" in bat and "--phase start" not in bat[bat.index(":allmember_wait"):bat.index(":allmember_done")])
    check("bat_flag_off_keeps_old_pass", 'if defined ALLMEMBER_ON (' in bat and bat.count('"%PYTHON%" relogin_one.py all') == 2)
    # ensure_armed evening still honours the disable file exactly as before
    ea_src = (ROOT / "tools" / "ops" / "ensure_armed.py").read_text(encoding="utf-8")
    check("evening_still_honours_disable_file", "[DISABLED]" in ea_src and "return 2" in ea_src.split("[DISABLED]", 1)[1][:200])
    wp = (ROOT / "src" / "purchasing" / "worker_pool.py").read_text(encoding="utf-8")
    check("boot_line_flag_gated_in_worker_pool", 'TARGET_ALLMEMBER_BOOT_LINE", "0") == "1"' in wp and "boot_line as _am_boot_line" in wp)
    check("app_py_untouched_by_this_build", "all_members" not in (ROOT / "app.py").read_text(encoding="utf-8"))
    # the real hook: WorkerPool.auto() prints the line (flag on) from a temp accounts file, never raises
    import io, contextlib
    import src.purchasing.worker_pool as WP
    e = Env(("member", "guest", "member"))
    old_cfg = WP.ACCOUNTS_CONFIG
    WP.ACCOUNTS_CONFIG = e.d / "config" / "target_accounts.json"
    try:
        os.environ["TARGET_ALLMEMBER_BOOT_LINE"] = "1"
        os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                WP.WorkerPool.auto()
            except Exception as ex:
                print(f"auto raised {ex!r}")
        out = buf.getvalue()
        check("worker_pool_auto_prints_boot_line", "[ALLMEMBER_BOOT]" in out and "auto raised" not in out, out[-400:])
        os.environ["TARGET_ALLMEMBER_BOOT_LINE"] = "0"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            WP.WorkerPool.auto()
        check("worker_pool_auto_flag_off_silent", "[ALLMEMBER_BOOT]" not in buf.getvalue())
    finally:
        WP.ACCOUNTS_CONFIG = old_cfg
        os.environ.pop("TARGET_START_ALL_MEMBERS", None)
        os.environ.pop("TARGET_ALLMEMBER_BOOT_LINE", None)


    # ================= verifier follow-up (12-10, round 2) =================
    # ---- 1. dead-but-member-looking jar: the refresh-only pass records it, the dead phase repairs it ----
    import relogin_one as R2
    d = Path(tempfile.mkdtemp(prefix="allm_dead_"))
    R2.ROOT, R2._LOGFILE = d, d / "relogin.log"
    R2._note_dead("business")
    R2._note_dead("alt-1")
    rec = json.loads((d / "state" / "all_member_dead.json").read_text())
    check("note_dead_records_accounts", set(rec) == {"business", "alt-1"} and "[ALLMEMBER_DEAD] business" in R2._LOGFILE.read_text(encoding="utf-8"), rec)
    R2.ROOT = ROOT
    e = Env()      # every jar reads member
    AM.DEAD_FILE = e.d / "state" / "all_member_dead.json"
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time() - 30}))
    os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
    f = Fake(e, {"business": ["ok"]})
    rc = AM.main(["--phase", "dead"], run=f, sleep=lambda s: None)
    check("dead_phase_repairs_member_looking_jar", [c[0] for c in f.calls] == ["business"] and rc == 0, f.calls)
    check("dead_phase_clears_record_and_spares_live_members", not AM.DEAD_FILE.exists() and all(c[0] == "business" for c in f.calls))
    f = Fake(e, {})
    check("dead_phase_empty_touches_nobody", AM.main(["--phase", "dead"], run=f) == 0 and f.calls == [])
    AM.DEAD_FILE.write_text(json.dumps({"alt-1": time.time() - 99999}))
    f = Fake(e, {})
    AM.main(["--phase", "dead"], run=f)
    check("dead_phase_ignores_stale_record", f.calls == [])
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time()}))
    AM.main(["--phase", "start"], run=Fake(e, {}))
    check("start_phase_discards_stale_dead_record", not AM.DEAD_FILE.exists())
    # a dead account is capped exactly like any other (cap 2 incl. ensure_armed stamp)
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time()}))
    EA.save_json(EA.STATE, {"last_forced_login": {"business": time.time() - 600}})
    f = Fake(e, {"business": ["fail", "fail"]})
    AM.main(["--phase", "dead"], run=f, sleep=lambda s: None)
    check("dead_phase_shares_the_cap", len(f.calls) == 1, f.calls)
    # a dead account whose login FAILS is not a member (the jar already read member before the login)
    e = Env()
    AM.DEAD_FILE = e.d / "state" / "all_member_dead.json"
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time() - 30}))
    f = Fake(e, {"business": ["fail", "fail"]})
    rc = AM.main(["--phase", "dead"], run=f, sleep=lambda s: None)
    dlog = AM.RELOGIN_LOG.read_text(encoding="utf-8")
    check("dead_phase_failed_login_rc20", rc == 20 and len(f.calls) == 2, (rc, f.calls))
    check("dead_phase_failed_login_not_logged_in", "LOGGED IN" not in dlog
          and "business=login_failed" in dlog and "members=2/3" in dlog, dlog[-500:])
    e = Env()
    AM.DEAD_FILE = e.d / "state" / "all_member_dead.json"
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time() - 30}))
    f = Fake(e, {"business": ["fail", "fail"]})
    v, _, msgs = run_repair(e, f, dead={"business": time.time()})
    check("dead_fail_verdict_login_failed", v["business"] == "login_failed" and v["primary"] == "member"
          and not any("LOGGED IN" in m for m in msgs), (v, msgs))
    e = Env()
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f, dead={"business": time.time()})
    check("dead_ok_verdict_member", v["business"] == "member" and len(f.calls) == 1, (v, f.calls))
    e = Env()
    f = Fake(e, {"business": ["code", "ok"]})
    v, _, msgs = run_repair(e, f, dead={"business": time.time()})
    check("dead_code_needs_code_one_call", v["business"] == "needs_code" and len(f.calls) == 1, (v, f.calls))
    # boot-skip regression: jar member + live boot-skip entry + failed login -> login_failed
    os.environ["TARGET_BOOT_SKIP_FAILED_W1"] = "1"
    e = Env()
    AM.SKIP_FILE.write_text(json.dumps({"accounts": {"business": {"ts": time.time() - 60}}}))
    f = Fake(e, {"business": ["fail", "fail"]})
    v, _, msgs = run_repair(e, f)
    check("bootskip_fail_stays_login_failed", v["business"] == "login_failed" and len(f.calls) == 2
          and not any("LOGGED IN" in m for m in msgs), (v, f.calls, msgs))
    os.environ.pop("TARGET_BOOT_SKIP_FAILED_W1")
    os.environ.pop("TARGET_START_ALL_MEMBERS")

    # ---- 2. the bat under cmd.exe with stub scripts: gate crash falls back; dead phase follows refresh ----
    if sys.platform == "win32":
        import subprocess
        bat_t = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
        i0 = bat_t.index('    set "ALLMEMBER_ON="')
        pre = bat_t[i0:bat_t.index('\n) else (\n    echo [INFO] config', i0)]
        j0 = bat_t.index('    set "AM_FALLBACK="\n    if not defined ALLMEMBER_ON')
        ex87 = bat_t[j0:bat_t.index('\n) else (\n    set /a RELOGIN_BURSTS=0', j0)]
        stub = (
            "import os, sys\n"
            "a = sys.argv[1:]\n"
            "name = os.path.basename(sys.argv[0])\n"
            "ph = a[a.index('--phase') + 1] if '--phase' in a else ''\n"
            "open('calls.txt', 'a').write(name + ' ' + ' '.join(a[:2]) + ' NO_TYPED=' + os.environ.get('RELOGIN_NO_TYPED_LOGIN', '') + '\\n')\n"
            "sys.exit(int(os.environ.get('STUB_RC_' + ph.upper(), '0')) if name == 'all_members.py' else 0)\n")

        def run_bat(snippet, master, rcs):
            h = Path(tempfile.mkdtemp(prefix="allm_bat_"))
            (h / "tools" / "ops").mkdir(parents=True)
            (h / "config").mkdir()
            (h / "config" / "target_accounts.json").write_text("{}")
            for n in ("tools/ops/all_members.py", "tools/ops/ensure_armed.py", "relogin_one.py"):
                (h / n).write_text(stub, encoding="utf-8")
            (h / "h.bat").write_text(
                "@echo off\r\nsetlocal enabledelayedexpansion\r\n"
                f'set "PYTHON={sys.executable}"\r\nset "RUNLOG={h}\\\\run.log"\r\n'
                f'set "TARGET_START_ALL_MEMBERS={master}"\r\nset "ENSURE_ARMED_EXIT87=1"\r\nset "EXITCODE=87"\r\n'
                + ('set "ALLMEMBER_ON=1"\r\n' if master in ("warn", "require") else "")
                + snippet.replace("\r\n", "\n").replace("\n", "\r\n") + "\r\n", encoding="utf-8")
            env = dict(os.environ)
            for k in list(env):
                if k.startswith(("STUB_RC_", "RELOGIN_NO_TYPED")):
                    env.pop(k)
            env.update({f"STUB_RC_{k.upper()}": str(v) for k, v in rcs.items()})
            subprocess.run(["cmd", "/c", str(h / "h.bat")], cwd=str(h), env=env, capture_output=True, timeout=120)
            calls = (h / "calls.txt").read_text().splitlines() if (h / "calls.txt").exists() else []
            runlog = (h / "run.log").read_text(errors="replace") if (h / "run.log").exists() else ""
            return [c.replace(" tools", "") for c in calls], runlog

        calls, rl_ = run_bat(pre, "warn", {"start": 20})
        check("bat_pre_rc20_refresh_only_then_dead_phase", calls == [
            "all_members.py --phase start NO_TYPED=", "relogin_one.py all NO_TYPED=1", "all_members.py --phase dead NO_TYPED="], calls)
        for rc in (1, 2):
            calls, rl_ = run_bat(pre, "warn", {"start": rc})
            check(f"bat_pre_gate_crash_rc{rc}_falls_back", calls == [
                "all_members.py --phase start NO_TYPED=", "relogin_one.py all NO_TYPED="] and "falling back" in rl_, (calls, rl_))
        calls, rl_ = run_bat(pre, "warn", {"start": 0})
        check("bat_pre_rc0_normal", calls[-1].startswith("all_members.py --phase dead") and "NO_TYPED=1" in calls[1], calls)
        calls, rl_ = run_bat(ex87, "warn", {"exit87": 1})
        check("bat_exit87_gate_crash_runs_legacy_and_unrestricted_relogin", calls == [
            "all_members.py --phase exit87 NO_TYPED=", "ensure_armed.py --mode exit87 NO_TYPED=", "relogin_one.py all NO_TYPED="]
            and "falling back" in rl_, (calls, rl_))
        calls, rl_ = run_bat(ex87, "warn", {"exit87": 20})
        check("bat_exit87_rc20_no_legacy_then_dead_phase", calls == [
            "all_members.py --phase exit87 NO_TYPED=", "relogin_one.py all NO_TYPED=1", "all_members.py --phase dead NO_TYPED="], calls)
        calls, rl_ = run_bat(ex87, "0", {})
        check("bat_exit87_flag_off_is_legacy", calls == ["ensure_armed.py --mode exit87 NO_TYPED=", "relogin_one.py all NO_TYPED="], calls)
    else:
        check("bat_harness_skipped_non_windows", True)

    # ---- 3a. a backward clock step (future-dated stamps) must not bypass the cap ----
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.ATTEMPTS_KEY: {"business": [time.time() + 7200, time.time() + 7300]}})
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("future_stamps_count_in_window", f.calls == [] and v["business"] == "login_failed" and any("cap reached" in m for m in msgs), (f.calls, msgs))
    EA.save_json(EA.STATE, {"last_forced_login": {"business": time.time() + 9000}, AM.ATTEMPTS_KEY: {"business": [time.time() + 7300]}})
    f = Fake(e, {"business": ["ok"]})
    run_repair(e, f)
    check("future_ensure_armed_stamp_counts", f.calls == [])

    # ---- 3b. ensure_armed's whole-file save must not erase the gate's keys ----
    e = Env(("member", "guest", "member"))
    t_old = time.time() - 3600
    EA.save_json(EA.STATE, {"last_forced_login": {"primary": t_old}})
    stale_in_memory = EA.load_json(EA.STATE, {})            # what evening() read earlier
    EA.save_json(EA.STATE, {"last_forced_login": {"primary": t_old, "business": time.time()},
                            AM.ATTEMPTS_KEY: {"business": [time.time()]}, AM.NEEDS_CODE_KEY: {"alt-1": time.time()}})
    EA.force_logins(Fake(e, {"business": ["fail"]}), [("business", e.jar("business"), "test")], stale_in_memory, 6.0, False, time.time() + 7 * 3600)
    after = json.loads(EA.STATE.read_text(encoding="utf-8"))
    check("ensure_armed_save_keeps_gate_attempts", AM.ATTEMPTS_KEY in after and AM.NEEDS_CODE_KEY in after, list(after))
    check("ensure_armed_save_keeps_newest_stamp", after["last_forced_login"]["business"] >= time.time() + 6 * 3600 and "primary" in after["last_forced_login"], after["last_forced_login"])

    # ---- 3c. an unwritable state file fails CLOSED ----
    e = Env(("member", "guest", "member"))
    real_save = EA.save_json_strict
    EA.save_json_strict = lambda p, data: False
    try:
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
    finally:
        EA.save_json_strict = real_save
    check("unwritable_state_no_login", f.calls == [] and v["business"] == "login_failed" and any("not persisted" in m for m in msgs), (f.calls, msgs))
    if EA.STATE.exists():
        EA.STATE.unlink()
    EA.STATE.mkdir()                    # a directory where the file belongs: unreadable
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    EA.STATE.rmdir()
    check("state_path_is_a_directory_no_login", f.calls == [] and v["business"] == "login_failed", (f.calls, msgs))

    # ---- 4. total budget ----
    os.environ["TARGET_ALLMEMBER_BUDGET_S"] = "300"
    e = Env(("guest", "guest", "guest"))
    clk = [1000.0]
    f = Fake(e, {n: ["fail", "fail"] for n in e.names})
    f.tick = lambda: clk.__setitem__(0, clk[0] + 400.0)         # each login "takes" 400 s
    msgs = []
    v = AM.repair(e.d, time.time(), run=f, sleep=lambda s: None, emit=msgs.append, clock=lambda: clk[0])
    check("budget_stops_new_logins", len(f.calls) == 1, f.calls)
    check("budget_logs_unrepaired_accounts", any("UNREPAIRED" in m and "business" in m and "alt-1" in m for m in msgs), msgs)
    check("budget_verdicts_not_member_rc20", set(v.values()) == {"login_failed"} and AM.RC_NOT_ALL == 20, v)
    check("budget_login_timeout_bounded", f.timeouts and max(f.timeouts) <= 300.0, f.timeouts)
    os.environ["TARGET_ALLMEMBER_BUDGET_S"] = "0"
    e = Env(("guest", "guest", "member"))
    f = Fake(e, {"primary": ["ok"], "business": ["ok"]})
    v, _, _ = run_repair(e, f)
    check("budget_zero_is_unbounded", v["primary"] == v["business"] == "member" and max(f.timeouts) == 600.0, (v, f.timeouts))
    os.environ.pop("TARGET_ALLMEMBER_BUDGET_S")
    # timeout kills the login's whole process tree (relogin_one + its Chrome), real subprocesses
    try:
        import psutil
        pidf = Path(tempfile.mkdtemp(prefix="allm_tree_")) / "gc.pid"
        code = ("import subprocess,sys,time;g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);"
                f"open(r'{pidf}','w').write(str(g.pid));time.sleep(120)")
        t0 = time.time()
        rc, out = AM.run_tree([sys.executable, "-c", code], timeout=3)
        gc = int(pidf.read_text())
        time.sleep(0.5)
        check("run_tree_timeout_rc124_fast", rc == 124 and time.time() - t0 < 30, (rc, out))
        check("run_tree_kills_grandchild", not psutil.pid_exists(gc) or psutil.Process(gc).status() == psutil.STATUS_ZOMBIE, gc)
        rc, out = AM.run_tree([sys.executable, "-c", "print('hi')"], timeout=30)
        check("run_tree_normal_returns_output", rc == 0 and "hi" in out, (rc, out))
    except ImportError:
        check("run_tree_psutil_missing_skipped", True)

    # ---- boot line follows the master flag ----
    import io, contextlib
    import src.purchasing.worker_pool as WP2
    e = Env(("member", "guest", "member"))
    old_cfg = WP2.ACCOUNTS_CONFIG
    WP2.ACCOUNTS_CONFIG = e.d / "config" / "target_accounts.json"
    try:
        os.environ["TARGET_ALLMEMBER_BOOT_LINE"] = "1"
        os.environ.pop("TARGET_START_ALL_MEMBERS", None)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            WP2.WorkerPool.auto()
        check("boot_line_silent_when_master_off", "[ALLMEMBER_BOOT]" not in buf.getvalue())
        os.environ["TARGET_START_ALL_MEMBERS"] = "0"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            WP2.WorkerPool.auto()
        check("boot_line_silent_when_master_0", "[ALLMEMBER_BOOT]" not in buf.getvalue())
        os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            WP2.WorkerPool.auto()
        check("boot_line_on_with_master_warn", "[ALLMEMBER_BOOT]" in buf.getvalue())
    finally:
        WP2.ACCOUNTS_CONFIG = old_cfg
        os.environ.pop("TARGET_ALLMEMBER_BOOT_LINE", None)
        os.environ.pop("TARGET_START_ALL_MEMBERS", None)

    # ================= verifier follow-up (12-10, round 3: D1-D10) =================
    import asyncio
    import subprocess
    from datetime import datetime

    # ---- D1: a PX wall is recorded, honoured for 6 h in every phase, and holds the other accounts ----
    for k in ("TARGET_ALLMEMBER_PX_HOLD_S",):
        os.environ.pop(k, None)
    e = Env(("member", "guest", "guest"))
    f = Fake(e, {"business": ["px", "ok"], "alt-1": ["ok"]})
    v, _, msgs = run_repair(e, f)
    st, _ = EA.load_state_strict(EA.STATE)
    check("d1_px_wall_persisted", v["business"] == "px_wall" and "business" in (st.get(AM.PX_KEY) or {}), (v, list(st)))
    check("d1_px_hold_other_account_no_login", [c[0] for c in f.calls] == ["business"] and v["alt-1"] == "login_failed"
          and any("PX wall on business" in m and "not typing a login" in m for m in msgs), (f.calls, v, msgs))
    # later phase / next exit-87 cycle: nobody types a login, the walled account keeps px_wall
    f = Fake(e, {"business": ["ok"], "alt-1": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("d1_px_wall_honoured_next_pass", f.calls == [] and v["business"] == "px_wall"
          and any("business=px_wall (recorded within 6 h; not retrying)" in m for m in msgs) and v["alt-1"] == "login_failed", (f.calls, v, msgs))
    os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
    AM.DEAD_FILE = e.d / "state" / "all_member_dead.json"
    AM.DEAD_FILE.write_text(json.dumps({"business": time.time()}))
    f = Fake(e, {"business": ["ok"], "alt-1": ["ok"]})
    rc = AM.main(["--phase", "dead"], run=f, sleep=lambda s: None)
    check("d1_dead_phase_does_not_retype_into_px_wall", f.calls == [] and rc == 20, (f.calls, rc))
    os.environ.pop("TARGET_START_ALL_MEMBERS")
    # hold expires (31+ min later) -> the other account may be logged in; the 6 h px record still stands
    f = Fake(e, {"business": ["ok"], "alt-1": ["ok"]})
    v, _, msgs = run_repair(e, f, now=time.time() + 1900)
    check("d1_hold_expires_after_30min", [c[0] for c in f.calls] == ["alt-1"] and v["alt-1"] == "member" and v["business"] == "px_wall", (f.calls, v))
    # the knob: 0 = no hold
    os.environ["TARGET_ALLMEMBER_PX_HOLD_S"] = "0"
    e = Env(("member", "guest", "guest"))
    f = Fake(e, {"business": ["px"], "alt-1": ["ok"]})
    v, _, _ = run_repair(e, f)
    check("d1_hold_knob_zero_disables", [c[0] for c in f.calls] == ["business", "alt-1"] and v["alt-1"] == "member", (f.calls, v))
    os.environ.pop("TARGET_ALLMEMBER_PX_HOLD_S")
    # the pass itself keeps holding even when the record cannot be written (D6 loud line too)
    e = Env(("member", "guest", "guest"))
    real_mp = AM.mark_px_wall
    AM.mark_px_wall = lambda a, ts: False
    _rw = EA.write_hold_file
    EA.write_hold_file = lambda k, a, t: False
    try:
        f = Fake(e, {"business": ["px"], "alt-1": ["ok"]})
        v, _, msgs = run_repair(e, f)
    finally:
        AM.mark_px_wall = real_mp
        EA.write_hold_file = _rw
    check("d6_px_mark_failure_is_loud", any("WARNING business" in m and "px_wall record could NOT be persisted" in m for m in msgs), msgs)
    check("d1_hold_in_memory_when_record_unwritable", [c[0] for c in f.calls] == ["business"] and v["alt-1"] == "login_failed", (f.calls, v))
    e = Env(("member", "guest", "member"))
    real_mc = AM.mark_needs_code
    AM.mark_needs_code = lambda a, ts: False
    _rw = EA.write_hold_file
    EA.write_hold_file = lambda k, a, t: False
    try:
        v, _, msgs = run_repair(e, Fake(e, {"business": ["code"]}))
    finally:
        AM.mark_needs_code = real_mc
        EA.write_hold_file = _rw
    check("d6_code_mark_failure_is_loud", any("WARNING business" in m and "needs_code record could NOT be persisted" in m for m in msgs), msgs)
    check("d6_mark_returns_bool", AM.mark_needs_code("business", time.time()) is True and AM.mark_px_wall("business", time.time()) is True)

    # ---- D2: boot_check sees the gate's own wrapper-log lines as pre-launch activity ----
    import tools.predrop.boot_check as bc2

    def wstamp(dt, frac=True):
        return f"[{dt.strftime('%a %m/%d/%Y %H:%M:%S')}" + (f".{dt.microsecond // 10000:02d}" if frac else "") + "]"
    nowd = datetime.now()
    lines = {
        "gate_start": wstamp(nowd) + " ALLMEMBER gate: all_members.py --phase start",
        "gate_done": wstamp(nowd) + " ALLMEMBER gate done code=20 (0 = all members, 20 = not all)",
        "dead_phase_done": wstamp(nowd) + " ALLMEMBER dead phase done code=20",
        "gate_runlog_no_fraction": wstamp(nowd, False) + " [ALLMEMBER] business: scripted forced login, attempt 1/2",
        "summary_runlog": wstamp(nowd, False) + " [ALLMEMBER] members=2/3 primary=member business=login_failed alt-1=member phase=start mode=warn",
    }
    for nm, ln in lines.items():
        dd = Path(tempfile.mkdtemp(prefix="allm_bc_"))
        (dd / "logs").mkdir()
        (dd / "logs" / "bot_restart_wrapper.log").write_text(
            wstamp(nowd) + " chrome target sign-out done code=0\n" + ln + "\n" + "=" * 74 + "\n  ALLMEMBER: 2/3 accounts\n", encoding="utf-8")
        check(f"d2_wrapper_last_ts_{nm}", bc2.wrapper_last_ts(dd) is not None, nm)
    dd = Path(tempfile.mkdtemp(prefix="allm_bc2_"))
    (dd / "logs" / "runs").mkdir(parents=True)
    prev = datetime.fromtimestamp(time.time() - 3 * 3600)
    (dd / "logs" / "runs" / f"run_{prev.strftime('%Y%m%d_%H%M%S')}.log").write_text("hello\n", encoding="utf-8")
    (dd / "logs" / "bot_restart_wrapper.log").write_text(
        f"{wstamp(prev)} launch #1 app.py\n{wstamp(prev)} app.py exited code=0\n{wstamp(nowd)} chrome target sign-out done code=0\n"
        + lines["gate_start"] + "\n" + lines["summary_runlog"] + "\n", encoding="utf-8")
    r = bc2.run_once(dd, None, time.time(), check_port=False)
    check("d2_run_once_pending_during_gate", r["verdict"] == "PENDING" and r["rows"][0]["id"] == "new_launch", r["rows"][:1])
    (dd / "logs" / "bot_restart_wrapper.log").write_text(
        f"{wstamp(prev)} launch #1 app.py\n{wstamp(prev)} app.py exited code=0\n", encoding="utf-8")
    check("d2_exit_line_is_not_prelaunch", bc2.wrapper_last_ts(dd) is None)
    (dd / "logs" / "bot_restart_wrapper.log").write_text(f"{wstamp(nowd)} some other step\n", encoding="utf-8")
    check("d2_unrelated_line_is_not_prelaunch", bc2.wrapper_last_ts(dd) is None)

    # ---- D3: the budget is shared across the phases of one wrapper start ----
    os.environ["TARGET_ALLMEMBER_BUDGET_S"] = "300"
    e = Env(("guest", "member", "member"))
    clk = [1000.0]
    f = Fake(e, {"primary": ["fail", "fail"]})
    f.tick = lambda: clk.__setitem__(0, clk[0] + 250.0)
    msgs = []
    AM.repair(e.d, time.time(), run=f, sleep=lambda s: None, emit=msgs.append, clock=lambda: clk[0], phase="start")
    rec = json.loads((e.d / "state" / AM.BUDGET_FILE).read_text())
    check("d3_start_records_spent", 249 < rec["spent"] < 600, rec)
    # dead phase: 50 s left -> still one login allowed, with the 60 s floor (<= remaining + 60)
    f2 = Fake(e, {"business": ["fail"]})
    msgs = []
    clk2 = [5000.0]
    f2.tick = lambda: clk2.__setitem__(0, clk2[0] + 10.0)
    jar(e.jar("business"), "member")
    jar(e.jar("primary"), "member")
    v = AM.repair(e.d, time.time(), run=f2, sleep=lambda s: None, emit=msgs.append, clock=lambda: clk2[0], phase="dead",
                  dead={"business": time.time()})
    check("d3_dead_phase_gets_only_the_remainder", len(f2.calls) == 1 and f2.timeouts[0] == 60.0 and f2.timeouts[0] <= (300 - rec["spent"]) + 60.0,
          (f2.calls, f2.timeouts, rec))
    check("d3_dead_phase_logs_prior_spend", any("already spent by earlier phases" in m for m in msgs), msgs)
    # a start that used the whole budget leaves the dead phase NO login at all, logged
    os.environ["TARGET_ALLMEMBER_BUDGET_S"] = "300"
    e = Env(("guest", "member", "member"))
    clk = [1000.0]
    f = Fake(e, {"primary": ["fail", "fail"]})
    f.tick = lambda: clk.__setitem__(0, clk[0] + 400.0)
    AM.repair(e.d, time.time(), run=f, sleep=lambda s: None, emit=lambda m: None, clock=lambda: clk[0], phase="exit87")
    jar(e.jar("primary"), "member")
    f3 = Fake(e, {"business": ["ok"]})
    msgs = []
    v = AM.repair(e.d, time.time(), run=f3, sleep=lambda s: None, emit=msgs.append, phase="dead", dead={"business": time.time()})
    check("d3_dead_phase_zero_left_no_login", f3.calls == [] and v["business"] == "login_failed"
          and any("budget 300s spent" in m and "no new logins" in m for m in msgs), (f3.calls, v, msgs))
    # a NEW start opens a fresh window
    f4 = Fake(e, {"business": ["ok"]})
    e2_msgs = []
    jar(e.jar("business"), "guest")
    v = AM.repair(e.d, time.time(), run=f4, sleep=lambda s: None, emit=e2_msgs.append, phase="start")
    check("d3_new_start_resets_window", [c[0] for c in f4.calls] == ["business"] and v["business"] == "member", (f4.calls, v))
    os.environ.pop("TARGET_ALLMEMBER_BUDGET_S")
    bat3 = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("d3_bat_comment_states_true_worst_case", "about 1405 s" in bat3 and "NOT 720 s" in bat3 and "total time the gate may spend" not in bat3)
    # (d) ensure_armed waits for the run log only as long as the gate is logging
    ea_src3 = (ROOT / "tools" / "ops" / "ensure_armed.py").read_text(encoding="utf-8")
    check("d3d_evening_uses_wait_for_run_log", "wait_for_run_log(t_start)" in ea_src3)
    e = Env()
    t0w = time.time() - 700
    clkw = [t0w]
    slp = lambda s: clkw.__setitem__(0, clkw[0] + s)      # noqa: E731
    real_nrl = EA.newest_run_log
    appears = [None]
    EA.newest_run_log = lambda after=0.0: (Path("run_x.log") if appears[0] is not None and clkw[0] >= appears[0] else None)
    try:
        wl = e.d / "logs" / "bot_restart_wrapper.log"
        wl.write_text("", encoding="utf-8")
        r = EA.wait_for_run_log(t0w, sleep=slp, clock=lambda: clkw[0])
        check("d3d_no_gate_lines_old_10min_behaviour", r is None and 600 <= clkw[0] - t0w <= 616, clkw[0] - t0w)
        wl.write_text(wstamp(nowd) + " ALLMEMBER gate: all_members.py --phase start\n", encoding="utf-8")
        clkw[0] = t0w
        appears[0] = t0w + 1300
        r = EA.wait_for_run_log(t0w, sleep=slp, clock=lambda: clkw[0])
        check("d3d_gate_activity_extends_wait", r == Path("run_x.log") and 1299 <= clkw[0] - t0w <= 1316, (r, clkw[0] - t0w))
        clkw[0] = t0w
        appears[0] = t0w + 5000
        r = EA.wait_for_run_log(t0w, sleep=slp, clock=lambda: clkw[0])
        check("d3d_hard_bound_30min", r is None and 1800 <= clkw[0] - t0w <= 1816, clkw[0] - t0w)
        wl.write_text(wstamp(nowd) + " app.py exited code=0\n", encoding="utf-8")
        clkw[0] = t0w
        r = EA.wait_for_run_log(t0w, sleep=slp, clock=lambda: clkw[0])
        check("d3d_non_gate_last_line_stops_at_10min", r is None and clkw[0] - t0w <= 616, clkw[0] - t0w)
    finally:
        EA.newest_run_log = real_nrl

    # ---- D4 / D5: the cap is enforced at the check AND under the lock ----
    e = Env(("member", "guest", "member"))
    real_ls = AM._load_state
    calls_ls = [0]

    def ls_flaky():
        calls_ls[0] += 1
        return real_ls() if calls_ls[0] == 1 else ({}, False)
    AM._load_state = ls_flaky
    try:
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
    finally:
        AM._load_state = real_ls
    check("d4_unreadable_state_at_cap_check_fails_closed", f.calls == [] and v["business"] == "login_failed"
          and any("unreadable at the cap check" in m for m in msgs), (f.calls, msgs))
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.ATTEMPTS_KEY: {"business": [time.time() - 60, time.time() - 30]}})
    check("d5_persist_attempt_blocked_under_lock", AM.persist_attempt("business", time.time(), cap=2, ext_root=e.d) == "blocked")
    st, _ = EA.load_state_strict(EA.STATE)
    check("d5_blocked_attempt_not_written", len(st[AM.ATTEMPTS_KEY]["business"]) == 2, st)
    check("d5_persist_attempt_ok_below_cap", AM.persist_attempt("primary", time.time(), cap=2, ext_root=e.d) == "ok")
    AM._load_state = lambda: ({}, True)          # the caller's stale pre-lock view: 0 attempts
    try:
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
    finally:
        AM._load_state = real_ls
    check("d5_race_two_gates_cannot_make_a_third_login", f.calls == [] and v["business"] == "login_failed"
          and any("another process logged in first" in m for m in msgs), (f.calls, v, msgs))

    # ---- D7: the bat sets ENSURE_ARMED_PROFILE_SIGNALS before the first gate call (one set line) ----
    check("d7_profile_signals_set_before_first_gate", bat3.index("set ENSURE_ARMED_PROFILE_SIGNALS=1") < bat3.index("all_members.py --phase start")
          and bat3.count("set ENSURE_ARMED_PROFILE_SIGNALS=1") == 1)

    # ---- D8: stall probe never logs a query string or an email, never hangs, never raises ----
    import relogin_one as R8
    cwd0 = os.getcwd()
    d8 = Path(tempfile.mkdtemp(prefix="allm_d8_"))
    os.chdir(d8)
    old_lf = R8._LOGFILE
    R8._LOGFILE = d8 / "relogin.log"

    class T8:
        def __init__(self, info, hang=False):
            self.info, self.hang = info, hang

        async def evaluate(self, js):
            if self.hang:
                await asyncio.sleep(120)
            return self.info

        async def save_screenshot(self, path):
            return None
    try:
        info = {"url": "https://www.target.com/login?email=jane.doe@example.com&token=abc#frag", "title": "Sign in jane.doe@example.com",
                "alerts": ["bad pw for jane.doe@example.com"], "headings": ["h"], "inputs": ["text:username"], "buttons": ["go"],
                "px": False, "otp": False, "text": "Welcome back jane.doe@example.com please sign in"}
        asyncio.run(R8._stall_probe(T8(info), "step"))
        txt = (d8 / "relogin.log").read_text(encoding="utf-8")
        check("d8_no_query_string_logged", "token=abc" not in txt and "email=" not in txt and "#frag" not in txt and "https://www.target.com/login" in txt, txt[:600])
        check("d8_email_masked", "jane.doe@example.com" not in txt and "jan***@example.com" in txt, txt[:600])
        t_h = time.time()
        asyncio.run(R8._stall_probe(T8(info, hang=True), "hang"))
        txt = (d8 / "relogin.log").read_text(encoding="utf-8")
        check("d8_hung_evaluate_times_out_without_raising", time.time() - t_h < 20 and "hang: probe failed" in txt, (time.time() - t_h, txt[-300:]))
        # exit codes 4/5 only for an explicit single-account call
        accts = [{"account_id": "business", "username": "b@example.invalid", "password": "x", "profile_dir": "p"}]
        R8.load_accounts = lambda cfg: accts
        R8._bot_is_running = lambda: False

        async def fake_relogin(acc, force=False, manual=False):
            R8._FAIL_KIND[acc["account_id"]] = "px_wall"
            return False
        R8.relogin_account = fake_relogin
        argv0 = sys.argv
        try:
            sys.argv = ["relogin_one.py", "all"]
            R8._FAIL_KIND.clear()
            rc_all = asyncio.run(R8.main())
            sys.argv = ["relogin_one.py", "business", "--force"]
            R8._FAIL_KIND.clear()
            rc_one = asyncio.run(R8.main())
        finally:
            sys.argv = argv0
        check("d8_exit_5_only_for_explicit_single_account", rc_one == 5 and rc_all == 1, (rc_one, rc_all))
    finally:
        os.chdir(cwd0)
        R8._LOGFILE = old_lf

    # ---- D9: the KILL comment no longer claims byte-for-byte ----
    check("d9_kill_comment_truthful", "reverts to the pre-12-10 pass byte for byte" not in bat3 and "same commands in the same order" in bat3)

    # ---- D10: no sys.path shadowing, importable both ways; boot_line leaves logs/ensure_armed.log alone ----
    code = ("import sys; sys.path.insert(0, r'%s'); before = list(sys.path); import tools.ops.all_members as m; "
            "import ensure_armed; assert m.ea.ROOT == m.ROOT; "
            "assert str(m.HERE) != sys.path[0]; print('OK', sys.path.index(str(m.HERE)) > 0)" % str(ROOT))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(ROOT))
    check("d10_import_as_package_resolves_and_does_not_shadow", out.returncode == 0 and "OK True" in out.stdout, (out.stdout, out.stderr[-300:]))
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "ops" / "all_members.py"), "--phase", "status"], capture_output=True, text=True,
                         timeout=60, cwd=str(ROOT), env={**os.environ, "TARGET_START_ALL_MEMBERS": "0"})
    check("d10_standalone_script_imports", out.returncode == 0 and "TARGET_START_ALL_MEMBERS is off" in out.stdout, (out.stdout, out.stderr[-300:]))
    e = Env(("member", "guest", "member"))
    os.environ["ENSURE_ARMED_PROFILE_SIGNALS"] = "1"
    real_pgs = EA.profile_guest_source
    EA.profile_guest_source = lambda a, n: (EA.log(f"[LOGIN] {a}: boot-probe signal void -- newer relogin.log success"), None)[1]
    real_log_fn = EA.log
    try:
        AM.classify(e.d, time.time())
        check("d10_control_classify_does_write_the_log", EA.LOG.exists() and "signal void" in EA.LOG.read_text(encoding="utf-8"))
        EA.LOG.unlink()
        bl = AM.boot_line(e.d)
        check("d10_boot_line_does_not_write_ensure_armed_log", bl.startswith("[ALLMEMBER_BOOT]") and not EA.LOG.exists() and EA.log is real_log_fn, (bl, EA.LOG.exists()))
    finally:
        EA.profile_guest_source = real_pgs
        os.environ.pop("ENSURE_ARMED_PROFILE_SIGNALS", None)

    # ================= verifier follow-up (12-10, round 4: E1-E7) =================
    def _iso(t):
        return datetime.fromtimestamp(t).isoformat(timespec="seconds")

    # ---- E1: typed attempts in relogin.log (any N/3) count; max() with the state-based count, never a sum ----
    e = Env(("member", "guest", "member"))
    T0 = time.time() - 300
    EA.save_json(EA.STATE, {"last_forced_login": {"business": T0}})
    with open(e.d / "logs" / "relogin.log", "w", encoding="utf-8") as fh:
        for i in (1, 2, 3):
            fh.write(f"{_iso(T0 + 40 * i)} [ACCOUNT] business: attempt {i}/3\n")
    st, _ = EA.load_state_strict(EA.STATE)
    check("e1_control_state_count_is_one", len(AM.recent_attempts(st, "business", time.time(), ext_root=e.d)) == 1)
    check("e1_attempt_count_counts_all_three", AM.attempt_count(st, "business", time.time(), ext_root=e.d) == (3, None))
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("e1_stamp_plus_3_typed_no_4th_login", f.calls == [] and v["business"] == "login_failed" and any("cap reached" in m for m in msgs), (f.calls, msgs))
    # the gate's own login (state list + one 'attempt 1/3' line) is ONE, not two
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["fail", "fail"]})
    t_own = time.time() - 60
    EA.save_json(EA.STATE, {AM.ATTEMPTS_KEY: {"business": [t_own]}, "last_forced_login": {"business": t_own}})
    (e.d / "logs" / "relogin.log").write_text(f"{_iso(t_own)} [ACCOUNT] business: attempt 1/3\n", encoding="utf-8")
    st, _ = EA.load_state_strict(EA.STATE)
    check("e1_max_not_sum_for_own_login", AM.attempt_count(st, "business", time.time(), ext_root=e.d)[0] == 1)
    v, _, _ = run_repair(e, f)
    check("e1_own_login_still_leaves_one_more", len(f.calls) == 1, f.calls)
    # window / unparsable / future timestamps
    e = Env(("member", "guest", "member"))
    with open(e.d / "logs" / "relogin.log", "w", encoding="utf-8") as fh:
        fh.write(f"{_iso(time.time() - 7 * 3600)} [ACCOUNT] business: attempt 1/3\n")       # outside the window
        fh.write("garbage-time [ACCOUNT] business: attempt 2/3\n")                              # unparsable -> in window
        fh.write(f"{_iso(time.time() + 7200)} [ACCOUNT] business: attempt 3/3\n")             # future -> in window
        fh.write(f"{_iso(time.time() - 60)} [ACCOUNT] primary: attempt 1/3\n")                 # another account
    check("e1_window_unparsable_future", AM.relogin_log_attempts("business", time.time(), root=e.d) == 2)
    check("e1_missing_log_is_zero", AM.relogin_log_attempts("business", time.time(), root=Path(tempfile.mkdtemp())) == 0)
    # exists but unreadable -> fail closed with a reason
    e = Env(("member", "guest", "member"))
    (e.d / "logs" / "relogin.log").mkdir()
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("e1_unreadable_relogin_log_fails_closed", f.calls == [] and v["business"] == "login_failed"
          and any("relogin.log unreadable" in m and "fail closed" in m for m in msgs), (f.calls, msgs))
    check("e1_persist_attempt_fails_closed_unreadable", AM.persist_attempt("business", time.time(), cap=2, ext_root=e.d) == "fail")

    # ---- E2: ensure_armed honours the gate's PX hold (strict and legacy paths) ----
    for flag in ("1", "0"):
        if flag == "1":
            os.environ["ENSURE_ARMED_PROFILE_SIGNALS"] = "1"
        else:
            os.environ.pop("ENSURE_ARMED_PROFILE_SIGNALS", None)
        e = Env(("member", "guest", "guest"))
        EA.save_json(EA.STATE, {AM.PX_KEY: {"business": time.time() - 100}})
        f = Fake(e, {"alt-1": ["ok"], "business": ["ok"]})
        st0 = EA.load_json(EA.STATE, {})
        r = EA.force_logins(f, [("alt-1", e.jar("alt-1"), "guest"), ("business", e.jar("business"), "guest")], st0, 6.0, False, time.time())
        lg = EA.LOG.read_text(encoding="utf-8")
        check(f"e2_px_hold_no_login_flag{flag}", f.calls == [] and "[LOGIN] alt-1: PX wall on business" in lg
              and "s ago -- hold, not typing a login" in lg, (f.calls, r, lg[-300:]))
        # hold expired (40 min) but the walled account itself stays held for 6 h; the other one may log in
        EA.save_json(EA.STATE, {AM.PX_KEY: {"business": time.time() - 2400}})
        f = Fake(e, {"alt-1": ["ok"], "business": ["ok"]})
        r = EA.force_logins(f, [("alt-1", e.jar("alt-1"), "guest"), ("business", e.jar("business"), "guest")],
                            EA.load_json(EA.STATE, {}), 6.0, False, time.time())
        check(f"e2_walled_account_held_6h_flag{flag}", [c[0] for c in f.calls] == ["alt-1"] and "PX wall" in r["business"], (f.calls, r))
        # no record = unchanged
        e = Env(("member", "guest", "guest"))
        f = Fake(e, {"alt-1": ["ok"], "business": ["ok"]})
        r = EA.force_logins(f, [("alt-1", e.jar("alt-1"), "guest"), ("business", e.jar("business"), "guest")], {}, 6.0, False, time.time())
        check(f"e2_no_record_unchanged_flag{flag}", [c[0] for c in f.calls] == ["alt-1", "business"], f.calls)
    os.environ["ENSURE_ARMED_PROFILE_SIGNALS"] = "1"
    os.environ["TARGET_ALLMEMBER_PX_HOLD_S"] = "0"
    e = Env(("member", "guest", "guest"))
    EA.save_json(EA.STATE, {AM.PX_KEY: {"business": time.time() - 100}})
    f = Fake(e, {"alt-1": ["ok"]})
    EA.force_logins(f, [("alt-1", e.jar("alt-1"), "guest")], EA.load_json(EA.STATE, {}), 6.0, False, time.time())
    check("e2_hold_knob_zero_disables_it", [c[0] for c in f.calls] == ["alt-1"], f.calls)
    os.environ.pop("TARGET_ALLMEMBER_PX_HOLD_S")
    os.environ.pop("ENSURE_ARMED_PROFILE_SIGNALS")
    check("e2_single_owner_of_default", "1800" not in (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8").split("def mode()")[1]
          and AM.PX_KEY == EA.PX_KEY and EA.px_hold_s() == 1800.0)

    # ---- E3: a timeout keeps what the child already printed ----
    rc, out = AM.run_tree([sys.executable, "-c", "import time; print('[LOGIN] FAILKIND post-password=px_wall', flush=True); time.sleep(60)"], timeout=4)
    check("e3_timeout_keeps_output_rc124", rc == 124 and "FAILKIND post-password=px_wall" in out and "timeout after" in out, (rc, out))
    check("e3_timeout_output_classifies_px", AM._kind_from(rc, out) == "px_wall", out)
    rc2, out2 = AM.run_tree([sys.executable, "-c", "import time; time.sleep(60)"], timeout=3)
    check("e3_silent_timeout_still_unclassified", rc2 == 124 and AM._kind_from(rc2, out2) == "" and "timeout after" in out2, (rc2, out2))
    e = Env(("member", "guest", "member"))
    seen = []

    def fake_to(cmd, env_extra=None, timeout=900):
        seen.append(cmd[2])
        return rc, out
    v, _, msgs = run_repair(e, fake_to)
    check("e3_px_before_timeout_no_second_round", seen == ["business"] and v["business"] == "px_wall", (seen, v))

    # ---- E4: a mark that cannot be written retries, then falls back to state/all_member_hold.json ----
    e = Env(("member", "guest", "guest"))
    nsl, real_once = [], AM._mark_once
    ncalls = [0]

    def flaky(key, acct, ts):
        ncalls[0] += 1
        return real_once(key, acct, ts) if ncalls[0] >= 3 else False
    AM._mark_once = flaky
    try:
        okm = AM._mark(AM.PX_KEY, "business", time.time(), sleep=nsl.append)
    finally:
        AM._mark_once = real_once
    check("e4_mark_retries_then_succeeds", okm and ncalls[0] == 3 and len(nsl) == 2 and not EA.hold_path().exists(), (okm, ncalls, nsl))
    EA.STATE.unlink()
    AM._mark_once = lambda k, a, t: False
    try:
        nsl = []
        okm = AM._mark(AM.PX_KEY, "business", time.time() - 10, sleep=nsl.append)
        AM._mark(AM.NEEDS_CODE_KEY, "alt-1", time.time() - 10, sleep=lambda s: None)
    finally:
        AM._mark_once = real_once
    hold = json.loads(EA.hold_path().read_text(encoding="utf-8"))
    check("e4_fallback_marker_written", okm and "business" in hold["px_wall"] and "alt-1" in hold["needs_code"] and len(nsl) == 2, (okm, hold))
    check("e4_recent_checks_read_fallback", AM.px_wall_recent({}, "business", time.time()) and AM.needs_code_recent({}, "alt-1", time.time())
          and not AM.px_wall_recent({}, "alt-1", time.time()) and AM.px_hold({}, time.time(), 1800.0)[0] == "business")
    f = Fake(e, {"alt-1": ["ok"], "business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("e4_next_process_honours_fallback_hold", f.calls == [] and v["business"] == "px_wall" and v["alt-1"] == "needs_code", (f.calls, v))
    os.environ["ENSURE_ARMED_PROFILE_SIGNALS"] = "1"
    f = Fake(e, {"alt-1": ["ok"], "business": ["ok"]})
    EA.force_logins(f, [("alt-1", e.jar("alt-1"), "guest")], {}, 6.0, False, time.time())
    os.environ.pop("ENSURE_ARMED_PROFILE_SIGNALS")
    check("e4_ensure_armed_reads_fallback_hold", f.calls == [], f.calls)
    # both fail -> False (the caller's loud WARNING)
    e = Env(("member", "guest", "guest"))
    real_wh = EA.write_hold_file
    EA.write_hold_file = lambda k, a, t: False
    AM._mark_once = lambda k, a, t: False
    try:
        check("e4_both_fail_returns_false", AM._mark(AM.PX_KEY, "business", time.time(), sleep=lambda s: None) is False)
        v, _, msgs = run_repair(e, Fake(e, {"business": ["px"], "alt-1": ["ok"]}))
    finally:
        AM._mark_once = real_once
        EA.write_hold_file = real_wh
    check("e4_both_fail_warning_still_loud", any("WARNING business" in m and "could NOT be persisted" in m for m in msgs), msgs)

    # ---- E5: boot_check padded hour + gate staleness ----
    import tools.predrop.boot_check as bc5
    for nm, line in (("frac", "[Sat 11/28/2026  8:35:55.02] sign-out done"), ("nofrac", "[Sat 11/28/2026  8:35:55] sign-out done"),
                     ("twodigit", "[Sat 11/28/2026 18:35:55.02] sign-out done")):
        dd = Path(tempfile.mkdtemp(prefix="allm_e5_"))
        (dd / "logs").mkdir()
        (dd / "logs" / "bot_restart_wrapper.log").write_text(line + "\n", encoding="utf-8")
        want = datetime(2026, 11, 28, 8 if nm != "twodigit" else 18, 35, 55).timestamp()
        check(f"e5a_padded_hour_{nm}", bc5.wrapper_last_ts(dd) == want, (nm, bc5.wrapper_last_ts(dd)))
    dd = Path(tempfile.mkdtemp(prefix="allm_e5b_"))
    (dd / "logs" / "runs").mkdir(parents=True)
    prev = datetime.fromtimestamp(time.time() - 3 * 3600)
    (dd / "logs" / "runs" / f"run_{prev.strftime('%Y%m%d_%H%M%S')}.log").write_text("hello\n", encoding="utf-8")
    t650 = datetime.fromtimestamp(time.time() - 650)
    for nm, tail, want_pending in (("gate_line", " [ALLMEMBER] business: scripted forced login, attempt 1/2", True),
                                   ("other_line", " chrome target sign-out done code=0", False)):
        (dd / "logs" / "bot_restart_wrapper.log").write_text(f"{wstamp(prev)} app.py exited code=0\n{wstamp(t650, False)}{tail}\n", encoding="utf-8")
        r = bc5.run_once(dd, None, time.time(), check_port=False)
        check(f"e5b_650s_old_{nm}_pending_is_{want_pending}", (r["verdict"] == "PENDING") == want_pending, r["verdict"])
    t730 = datetime.fromtimestamp(time.time() - 730)
    (dd / "logs" / "bot_restart_wrapper.log").write_text(f"{wstamp(t730, False)} [ALLMEMBER] x: scripted forced login, attempt 1/2\n", encoding="utf-8")
    check("e5b_gate_line_730s_old_not_pending", bc5.run_once(dd, None, time.time(), check_port=False)["verdict"] != "PENDING")
    # wait_for_run_log with a padded-hour (00:00-09:59) pre-launch line. DIFFERS FROM HEAD: at HEAD such a line did not
    # parse, so wait_for_run_log stopped at the base 10 min at night; now a fresh padded pre-launch line extends the
    # wait (<= 30 min hard bound), exactly as a two-digit-hour line always did. Accepted behaviour change, pinned here.
    e = Env()
    dtp = datetime.now().replace(hour=8, minute=35, second=55, microsecond=0)
    t0p = dtp.timestamp() - 100
    clkp = [t0p]
    slp5 = lambda s: clkp.__setitem__(0, clkp[0] + s)      # noqa: E731
    real_nrl5 = EA.newest_run_log
    app5 = [t0p + 1300]
    EA.newest_run_log = lambda after=0.0: (Path("run_p.log") if clkp[0] >= app5[0] else None)
    try:
        (e.d / "logs" / "bot_restart_wrapper.log").write_text(
            f"[{dtp.strftime('%a %m/%d/%Y')} {dtp.hour:2d}:{dtp.strftime('%M:%S')}.12] ALLMEMBER gate: all_members.py --phase start\n", encoding="utf-8")
        r = EA.wait_for_run_log(t0p, sleep=slp5, clock=lambda: clkp[0])
        check("e5_wait_padded_hour_line_extends_wait_NEW_vs_HEAD", r == Path("run_p.log") and 1299 <= clkp[0] - t0p <= 1316, (r, clkp[0] - t0p))
        clkp[0] = t0p
        app5[0] = t0p + 5000
        r = EA.wait_for_run_log(t0p, sleep=slp5, clock=lambda: clkp[0])
        check("e5_wait_padded_hour_still_bounded_30min", r is None and 1800 <= clkp[0] - t0p <= 1816, clkp[0] - t0p)
        (e.d / "logs" / "bot_restart_wrapper.log").write_text(
            f"[{dtp.strftime('%a %m/%d/%Y')} {dtp.hour:2d}:{dtp.strftime('%M:%S')}.12] app.py exited code=0\n", encoding="utf-8")
        clkp[0] = t0p
        r = EA.wait_for_run_log(t0p, sleep=slp5, clock=lambda: clkp[0])
        check("e5_wait_non_prelaunch_newest_line_is_old_10min", r is None and 600 <= clkp[0] - t0p <= 616, clkp[0] - t0p)
    finally:
        EA.newest_run_log = real_nrl5

    # ---- E6: the jar is re-checked before round 2 ----
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["fail", "ok"]})

    def hand_login(sec):
        jar(e.jar("business"), "member")
    msgs = []
    v = AM.repair(e.d, time.time(), run=f, sleep=hand_login, emit=msgs.append)
    check("e6_member_after_retry_delay_no_second_login", len(f.calls) == 1 and v["business"] == "member"
          and any("became a member during the retry delay" in m for m in msgs), (f.calls, v, msgs))
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["fail", "fail"]})
    v, _, _ = run_repair(e, f)
    check("e6_still_guest_second_round_types", len(f.calls) == 2, f.calls)
    os.environ["TARGET_BOOT_SKIP_FAILED_W1"] = "1"
    e = Env()
    AM.SKIP_FILE.write_text(json.dumps({"accounts": {"business": {"ts": time.time() - 60}}}))
    f = Fake(e, {"business": ["fail", "fail"]})
    v, _, _ = run_repair(e, f)
    os.environ.pop("TARGET_BOOT_SKIP_FAILED_W1")
    check("e6_jar_was_member_case_not_skipped", len(f.calls) == 2 and v["business"] == "login_failed", (f.calls, v))

    # ---- E7: malformed jars classify as guest; main() never leaks an exception ----
    for nm, payload in (("null_cookies", {"cookies": None}), ("list", []), ("bad_cookie", {"cookies": ["x", 3]})):
        e = Env(("member", "member", "member"))
        e.jar("business").write_text(json.dumps(payload), encoding="utf-8")
        try:
            c = AM.classify(e.d, time.time())
            okc = c["business"]["verdict"] == "guest" and c["primary"]["verdict"] == "member"
            why = c["business"]["why"]
        except Exception as ex:
            okc, why = False, repr(ex)
        # a jar that happens to parse as guest via jar_state's own handling is fine too; the contract is: no raise
        check(f"e7_malformed_jar_{nm}_no_raise_guest", okc, why)
    e = Env(("member", "member", "member"))
    e.jar("business").write_text(json.dumps({"cookies": None}), encoding="utf-8")
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("e7_malformed_jar_gets_capped_login", [c[0] for c in f.calls] == ["business"] and v["business"] == "member"
          and any("jar unreadable (" in m for m in msgs) or [c[0] for c in f.calls] == ["business"], (f.calls, msgs))
    os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
    real_cl = AM.classify

    def boom(*a, **k):
        raise RuntimeError("SECRET-jar-data")
    AM.classify = boom
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = AM.main(["--phase", "recheck"])
    finally:
        AM.classify = real_cl
        os.environ.pop("TARGET_START_ALL_MEMBERS")
    outm = buf.getvalue()
    check("e7_main_internal_error_one_line_rc1", rc == 1 and "[ALLMEMBER] internal error RuntimeError" in outm
          and "SECRET" not in outm and "Traceback" not in outm, (rc, outm))

    # ---- E8 text pins ----
    am_src = (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8")
    bat8 = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("e8_bat_overrun_and_disable_notes", "793 s" in bat8 and "FULL budget" in bat8 and "does NOT stop this gate's forced logins" in bat8
          and "TARGET_START_ALL_MEMBERS=0 is the switch" in bat8 and "honour the SAME hold" in bat8)
    check("e8_docstring_notes", "793 s" in am_src and "does NOT stop this gate's forced logins" in am_src and "ensure_armed (scheduled runs" in am_src)

    # ---- F1: malformed jar + FAILED login (jar not rewritten) must not raise anywhere ----
    for nm, payload in (("null", {"cookies": None}), ("int", {"cookies": 5}), ("unhashable", {"cookies": [{"name": ["x"]}]})):
        e = Env(("member", "member", "guest"))
        e.jar("business").write_text(json.dumps(payload), encoding="utf-8")
        f = Fake(e, {"business": ["fail", "fail"], "alt-1": ["ok"]})
        os.environ["TARGET_START_ALL_MEMBERS"] = "warn"
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = AM.main(["--phase", "start"], run=f, sleep=lambda s: None)
        finally:
            os.environ.pop("TARGET_START_ALL_MEMBERS", None)
        o = buf.getvalue()
        sm = [ln for ln in o.splitlines() if "[ALLMEMBER] members=" in ln]
        check(f"f1_malformed_{nm}_failed_login_rc20_no_exception",
              rc == 20 and "internal error" not in o and sm and "business=login_failed" in sm[-1]
              and "alt-1=member" in sm[-1] and "business" in [c[0] for c in f.calls] and "alt-1" in [c[0] for c in f.calls], (rc, o[-400:]))
    check("f1_helper_never_raises", AM._jar_state_safe(Path(tempfile.mkdtemp()) / "nope.json", time.time())[0] is True)

    # ---- F2: _kind_from branches ----
    check("f2_rc5_beats_earlier_needs_code", AM._kind_from(5, "FAILKIND password=needs_code\nFAILKIND post-password=px_wall\n") == "px_wall")
    check("f2_rc4_is_needs_code", AM._kind_from(4, "") == "needs_code" and AM._kind_from(4, "FAILKIND x=px_wall") == "needs_code")
    check("f2_rc124_last_kind_needs_code", AM._kind_from(124, "FAILKIND a=stall\nFAILKIND b=needs_code\n") == "needs_code")
    # 12-13 (H3, deliberate rule change): the exit code decides; the text is read only for rc 124 / no rc
    check("f2_rc124_any_px_wins", AM._kind_from(124, "FAILKIND a=px_wall\nFAILKIND b=needs_code\n") == "px_wall"
          and AM._kind_from(124, "FAILKIND a=needs_code\nFAILKIND b=px_wall\n") == "px_wall")
    check("f2_rc1_text_ignored_now", AM._kind_from(1, "FAILKIND a=px_wall\nFAILKIND b=needs_code\n") == ""
          and AM._kind_from(1, "FAILKIND a=needs_code\n") == "" and AM._kind_from(0, "FAILKIND a=px_wall") == "")
    check("f2_rc1_last_kind_stall_is_empty", AM._kind_from(1, "FAILKIND a=needs_code\nFAILKIND b=stall\n") == "" and AM._kind_from(1, "") == "")

    # ---- F3: save_state_preserving keeps gate-owned keys from disk ----
    e = Env()
    t_now = time.time()
    EA.save_json(EA.STATE, {"last_forced_login": {}, AM.PX_KEY: {"alt-1": t_now - 86400}})
    snapshot = EA.load_json(EA.STATE, {})
    EA.save_json(EA.STATE, {"last_forced_login": {}, AM.PX_KEY: {"alt-1": t_now - 86400, "business": t_now},
                            AM.NEEDS_CODE_KEY: {"primary": t_now}, AM.ATTEMPTS_KEY: {"business": [t_now]}})
    snapshot["extra_key"] = 1
    EA.save_state_preserving(snapshot)
    after = json.loads(EA.STATE.read_text(encoding="utf-8"))
    check("f3_gate_owned_keys_disk_wins", set(after[AM.PX_KEY]) == {"alt-1", "business"} and "primary" in after[AM.NEEDS_CODE_KEY]
          and after[AM.ATTEMPTS_KEY] == {"business": [t_now]} and after.get("extra_key") == 1, after)

    # ---- F4: garbage / pre-1970 wrapper timestamp is an unparsable line, not a crash ----
    dd = Path(tempfile.mkdtemp(prefix="allm_f4_"))
    (dd / "logs").mkdir()
    (dd / "logs" / "bot_restart_wrapper.log").write_text("[Wed 01/01/1969 10:00:00] ALLMEMBER x\n", encoding="utf-8")
    try:
        r4 = bc2.wrapper_last_ts(dd)
        raised = False
    except Exception:
        r4, raised = "x", True
    check("f4_pre1970_wrapper_line_no_raise", not raised and r4 is None, r4)


    # ================= 12-13: untyped attempts (login page never offered the username field) =================
    from datetime import datetime as _dt2

    def _iso2(t):
        return _dt2.fromtimestamp(t).isoformat(timespec="seconds")

    # G1: an untyped attempt does not consume the typed cap (2 untyped opens, then a typed login still allowed)
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {})
    f = Fake(e, {"business": ["untyped", "untyped"]})
    v, _, msgs = run_repair(e, f)
    st, _ = EA.load_state_strict(EA.STATE)
    check("g1_untyped_both_rounds_ran", len(f.calls) == 2 and v["business"] == "login_failed", (f.calls, v, msgs))
    check("g1_untyped_not_in_typed_list", not (st.get(AM.ATTEMPTS_KEY) or {}).get("business")
          and not (st.get("last_forced_login") or {}).get("business"), st)
    check("g1_untyped_recorded_in_own_key", len((st.get(AM.UNTYPED_KEY) or {}).get("business", [])) == 2, st)
    check("g1_untyped_message", any("login page did not offer a username field (nothing typed; untyped 1/4 in 6 h)" in m for m in msgs)
          and any("untyped 2/4 in 6 h" in m for m in msgs), msgs)
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("g1_typed_cap_untouched_login_still_runs", len(f.calls) == 1 and v["business"] == "member", (f.calls, v, msgs))

    # G2: the untyped cap (default 4) stops further page-opens
    e = Env(("member", "guest", "member"))
    now_ = time.time()
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: {"business": [now_ - 3000, now_ - 2000, now_ - 1000, now_ - 500]}})
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("g2_untyped_cap_4_blocks_open", f.calls == [] and v["business"] == "login_failed"
          and any("untyped page-open cap reached (4/4 in 6 h" in m for m in msgs), (f.calls, v, msgs))
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: {"business": [now_ - 3000, now_ - 2000, now_ - 1000]}})
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("g2_three_untyped_still_allows_one", len(f.calls) == 1 and v["business"] == "member", (f.calls, v))
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: {"business": [now_ - 7 * 3600] * 6}})
    f = Fake(e, {"business": ["ok"]})
    v, _, _ = run_repair(e, f)
    check("g2_old_untyped_age_out", len(f.calls) == 1 and v["business"] == "member", (f.calls, v))
    os.environ["TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H"] = "1"
    e = Env(("member", "guest", "member"))
    f = Fake(e, {"business": ["untyped", "untyped"]})
    v, _, msgs = run_repair(e, f)
    check("g2_cap_env_knob_1", len(f.calls) == 1 and any("untyped page-open cap reached (1/1" in m for m in msgs), (f.calls, msgs))
    os.environ.pop("TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H")
    check("g2_gate_owned_key_listed", AM.UNTYPED_KEY in EA._GATE_OWNED_KEYS)
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: {"business": [now_]}})
    EA.save_state_preserving({"last_forced_login": {}})
    check("g2_gate_owned_key_survives_ensure_armed_save",
          json.loads(EA.STATE.read_text(encoding="utf-8")).get(AM.UNTYPED_KEY) == {"business": [now_]})

    # G3: px_wall classified on an UNTYPED attempt still records the hold exactly like a typed one
    e = Env(("member", "guest", "guest"))
    EA.save_json(EA.STATE, {})
    f = Fake(e, {"business": ["untyped_px"], "alt-1": ["ok"]})
    v, _, msgs = run_repair(e, f)
    st, _ = EA.load_state_strict(EA.STATE)
    check("g3_px_on_untyped_sets_record", v["business"] == "px_wall" and "business" in (st.get(AM.PX_KEY) or {}), (v, list(st)))
    check("g3_px_on_untyped_holds_others", [c[0] for c in f.calls] == ["business"] and v["alt-1"] == "login_failed"
          and any("PX wall on business" in m for m in msgs), (f.calls, v, msgs))
    check("g3_px_untyped_not_typed", not (st.get(AM.ATTEMPTS_KEY) or {}).get("business")
          and len((st.get(AM.UNTYPED_KEY) or {}).get("business", [])) == 1, st)

    # G4: relogin.log pairing -- attempt line + typed=0 -> not counted; no result line -> counted; typed=1 -> counted
    e = Env(("member", "guest", "member"))
    lg = e.d / "logs" / "relogin.log"
    t0 = time.time() - 600
    def _w(lines):
        lg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _w([f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3",
        f"{_iso2(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("g4_attempt_plus_typed0_not_counted", AM.relogin_log_attempts("business", time.time(), root=e.d) == 0)
    check("g4_external_login_ts_skips_untyped", EA.external_login_ts("business", time.time(), 6, e.d) == 0.0)
    _w([f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3"])
    check("g4_attempt_without_result_counted", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1)
    check("g4_external_login_ts_sees_typed", EA.external_login_ts("business", time.time(), 6, e.d) > 0)
    _w([f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3",
        f"{_iso2(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=1 username_typed=1 kind=stall"])
    check("g4_typed1_counted", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1)
    _w([f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3", f"{_iso2(t0 + 10)} [ACCOUNT] business: attempt 2/3",
        f"{_iso2(t0 + 20)} [ACCOUNT] business: attempt 3/3",
        f"{_iso2(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=2 username_typed=2 kind=stall"])
    check("g4_three_lines_typed2_counts_two", AM.relogin_log_attempts("business", time.time(), root=e.d) == 2)
    # a result line of ANOTHER account does not pair; an unclosed group before a new 'attempt 1/3' counts in full
    _w([f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3",
        f"{_iso2(t0 + 5)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall",
        f"{_iso2(t0 + 60)} [ACCOUNT] business: attempt 1/3",
        f"{_iso2(t0 + 90)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("g4_other_account_result_not_paired", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1)
    # today's two 13:2x lines (old counter logged attempts=1) still count as typed
    _w([f"{_iso2(t0)} [ACCOUNT] primary: attempt 1/3",
        f"{_iso2(t0 + 40)} [RESULT] primary: FX-1210 actual typed attempts=1 kind=stall",
        f"{_iso2(t0 + 100)} [ACCOUNT] primary: attempt 1/3",
        f"{_iso2(t0 + 140)} [RESULT] primary: FX-1210 actual typed attempts=1 kind=stall"])
    check("g4_old_format_result_lines_count_typed", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 2)
    # end to end: untyped call whose output lands in relogin.log must not count at the cap check either
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {})
    (e.d / "logs" / "relogin.log").write_text(
        f"{_iso2(t0)} [ACCOUNT] business: attempt 1/3\n{_iso2(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall\n"
        f"{_iso2(t0 + 100)} [ACCOUNT] business: attempt 1/3\n{_iso2(t0 + 130)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall\n",
        encoding="utf-8")
    f = Fake(e, {"business": ["ok"]})
    v, _, _ = run_repair(e, f)
    check("g4_log_untyped_pairs_do_not_trip_typed_cap", len(f.calls) == 1 and v["business"] == "member", (f.calls, v))
    check("g4_typed_from_output", AM.typed_from_output("x\n[RESULT] a: FX-1210 actual typed attempts=0 username_typed=0 kind=stall") == 0
          and AM.typed_from_output("[RESULT] a: FX-1210 actual typed attempts=2 kind=stall") == 2 and AM.typed_from_output("nothing") is None)

    # G5: relogin_one -- classifier + probe on a "username-missing" page; typed counters; early returns probe
    import relogin_one as R5
    check("g5_cls_username_missing_px_wall", R5._classify_info({"title": "Target", "text": "", "headings": [], "px": True}) == "px_wall")
    check("g5_cls_username_missing_press_hold", R5._classify_info({"text": "Press & Hold to confirm you are a human", "px": False}) == "px_wall")
    check("g5_cls_username_missing_blank_is_stall", R5._classify_info({"title": "", "text": "", "px": False, "bodyLen": 0}) == "stall")
    src5 = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
    check("g5_username_missing_probed", 'await _stall_probe(tab, "username-missing")' in src5
          and src5.index('username field NOT found') < src5.index('_stall_probe(tab, "username-missing")'))
    check("g5_other_early_returns_probed", 'await _stall_probe(tab, "password-missing")' in src5 and 'await _stall_probe(tab, "password-vanished")' in src5)
    check("g5_probe_logs_cookie_names_and_px", "cookieNames" in src5 and "px-captcha" in src5 and "px_iframes" in src5
          and "login|session|token|px|_px" in src5 and "cookie_names(non-HttpOnly, filtered)" in src5)
    check("g5_probe_never_logs_cookie_values", ".filter(c => c.indexOf('=') > 0).map(c => c.split('=')[0].trim())" in src5)
    check("g5_typed_counter_at_password_submit", src5.index("_PW_SUBMITTED += 1") < src5.index('await _advance(tab, _password_present, "password")')
          and src5.index("_PW_SUBMITTED += 1") > src5.index("password typed + verified") - 400
          and "username_typed={_USERNAME_TYPED}" in src5 and "actual typed attempts={_PW_SUBMITTED}" in src5)

    class _Tab:
        def __init__(self, info=None, boom=False):
            self.info, self.boom, self.shots, self.url = info, boom, [], "https://www.target.com/login"
        async def get(self, u):
            return None
        async def evaluate(self, js, *a, **k):
            if self.boom:
                raise RuntimeError("cdp gone")
            return self.info
        async def save_screenshot(self, path):
            self.shots.append(path)
            raise OSError("no disk in test")

    _tmplog = Path(tempfile.mkdtemp(prefix="allm_g5_")) / "relogin.log"
    R5._LOGFILE = _tmplog
    _real_sleep, _real_find = asyncio.sleep, R5._find_input
    async def _nosleep(*a, **k):
        return None
    async def _nofind(*a, **k):
        return None
    asyncio.sleep, R5._find_input = _nosleep, _nofind
    os.environ["TARGET_LOGIN_CLASSIFY"] = "1"
    try:
        info_px = {"url": "https://www.target.com/login?client_id=x&token=SECRET#frag", "title": "Access to this page", "px": True,
                   "pxEl": 1, "pxFrame": 1, "frames": 2, "ready": "complete", "bodyLen": 40,
                   "cookieNames": ["_px3", "login-session"], "alerts": [], "headings": ["Press & Hold"], "inputs": [], "buttons": [],
                   "text": "Press & Hold to confirm you are a human"}
        tb = _Tab(info_px)
        R5._USERNAME_TYPED = R5._PW_SUBMITTED = 0
        okk = asyncio.run(R5.login(tb, "primary@example.invalid", "pw"))
        txt = _tmplog.read_text(encoding="utf-8")
        check("g5_login_username_missing_returns_false_and_px_wall", okk is False and R5._LAST_FAIL_KIND == "px_wall", R5._LAST_FAIL_KIND)
        check("g5_login_username_missing_probe_lines", "username field NOT found" in txt and "FAILKIND username-missing=px_wall" in txt
              and "username-missing: url='https://www.target.com/login'" in txt and "SECRET" not in txt
              and "cookie_names(non-HttpOnly, filtered)=['_px3', 'login-session']" in txt and "px_elements=1 px_iframes=1" in txt, txt[-900:])
        check("g5_login_nothing_typed", R5._USERNAME_TYPED == 0 and R5._PW_SUBMITTED == 0)
        check("g5_screenshot_attempted_and_failure_survived", len(tb.shots) == 1 and "screenshot failed" in txt)
        # a probe against a dead tab never raises and leaves a plain stall
        R5._LAST_FAIL_KIND = ""
        asyncio.run(R5._stall_probe(_Tab(boom=True), "username-missing"))
        check("g5_probe_never_raises_on_dead_tab", "probe failed" in _tmplog.read_text(encoding="utf-8"))
        # a hung evaluate is bounded by the probe's own timeout (shortened here)
        class _Hang(_Tab):
            async def evaluate(self, js, *a, **k):
                await _real_sleep(30)
        _rwf = asyncio.wait_for
        asyncio.wait_for = lambda c, timeout: _rwf(c, timeout=0.2)
        try:
            t_h = time.time()
            asyncio.run(R5._stall_probe(_Hang(), "username-missing"))
            check("g5_probe_bounded_on_hung_evaluate", time.time() - t_h < 5)
        finally:
            asyncio.wait_for = _rwf
    finally:
        asyncio.sleep, R5._find_input = _real_sleep, _real_find
        os.environ.pop("TARGET_LOGIN_CLASSIFY", None)

    # G6: no SyntaxWarning in any of the four modules (compile with warnings as errors)
    import warnings
    for rel in ("tools/ops/all_members.py", "relogin_one.py", "tools/ops/ensure_armed.py", "tools/predrop/boot_check.py"):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                compile((ROOT / rel).read_text(encoding="utf-8"), rel, "exec")
            okw = True
        except Exception as ex:
            okw = repr(ex)
        check(f"g6_no_syntaxwarning_{Path(rel).stem}", okw is True, okw)

    # G7: the bat arms the untyped cap next to the other ALLMEMBER lines
    bat7 = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("g7_bat_arms_untyped_cap", "set TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H=4" in bat7)

    # G8: FX-1213-SIGNOUT -- RELOGIN_SIGNOUT_HARD (flag off = the old call sequence; on = hard clear + probe)
    import asyncio as _aio
    import re as _re8
    import zendriver as _uc8
    bat8 = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("g8_bat_arms_signout_hard_once", len(_re8.findall(r"(?m)^set RELOGIN_SIGNOUT_HARD=1\s*$", bat8)) == 1 and "FX-1213-SIGNOUT" in bat8)
    check("g8_flag_not_in_ea_login_env_pinned_by_money_diff", "RELOGIN_SIGNOUT_HARD" not in EA.LOGIN_ENV)
    check("g8_flag_reaches_gate_forced_login_env",
          'env.setdefault("RELOGIN_SIGNOUT_HARD"' in (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8")
          and (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8").index('env.setdefault("RELOGIN_SIGNOUT_HARD"')
          < (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8").index('"relogin_one.py", a, "--force"]'))
    check("g8_gate_passes_login_env", "env = dict(ea.LOGIN_ENV)" in (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8"))
    check("g8_ensure_armed_runs_use_login_env",
          (ROOT / "tools" / "ops" / "ensure_armed.py").read_text(encoding="utf-8").count('"--force"], env_extra=LOGIN_ENV') == 2)
    import relogin_one as R8

    class _T8Tab:
        """Fake tab. Records every call. `sessioned` = list of verdicts for successive /account loads (True = stays)."""
        def __init__(self, sessioned, fail_cdp=False):
            self.calls, self.url, self.sess, self.n, self.fail_cdp = [], "", list(sessioned), 0, fail_cdp
        async def get(self, u):
            self.calls.append(("get", u))
            if u.endswith("/account"):
                stay = self.sess[min(self.n, len(self.sess) - 1)]
                self.n += 1
                self.url = "https://www.target.com/account" if stay else "https://www.target.com/login?client_id=x"
            else:
                self.url = u
        async def evaluate(self, js, *a, **k):
            self.calls.append(("evaluate", js[:30]))
            if "location.href" in js:
                return self.url
            return None
        async def send(self, cmd):
            m = cmd.gi_frame.f_code.co_name if hasattr(cmd, "gi_frame") else str(cmd)
            self.calls.append(("send", m))
            if self.fail_cdp and m != "get_cookies":
                raise RuntimeError("unsupported")
            if m == "get_cookies":
                return []
            return None

    _log8 = Path(tempfile.mkdtemp(prefix="allm_g8_")) / "relogin.log"
    R8._LOGFILE = _log8
    _rs8, _re_find8, _re_exp = _aio.sleep, R8._find_input, R8._export_cookies
    async def _ns(*a, **k):
        return None
    async def _ne(tab):
        return []
    _aio.sleep, R8._export_cookies = _ns, _ne
    try:
        os.environ.pop("RELOGIN_SIGNOUT_HARD", None)
        t_off = _T8Tab([True])
        r_off = _aio.run(R8.full_signout(t_off))
        seq_off = [c[0] + ":" + (c[1] if c[0] == "get" or c[0] == "send" else "evaluate") for c in t_off.calls]
        check("g8_off_identical_sequence", r_off is False and seq_off == [
            "get:https://www.target.com", "evaluate:evaluate", "send:clear_browser_cookies",
            "get:https://www.target.com/account"], seq_off)
        check("g8_off_no_incomplete_flag_no_extra_fields", R8._SIGNOUT_INCOMPLETE is False
              and "hard clear" not in _log8.read_text(encoding="utf-8")
              and "sut=" not in _log8.read_text(encoding="utf-8"))
        os.environ["RELOGIN_SIGNOUT_HARD"] = "1"
        # on, signed out at once: no hard clear, no probe flag, extras logged
        t_a = _T8Tab([False])
        check("g8_on_signed_out_no_escalation", _aio.run(R8.full_signout(t_a)) is True and R8._SIGNOUT_INCOMPLETE is False
              and not any(c[1] == "clear_data_for_origin" for c in t_a.calls))
        # on, first sessioned, second clean; every CDP call fails
        t_b = _T8Tab([True, False], fail_cdp=True)
        r_b = _aio.run(R8.full_signout(t_b))
        txt8 = _log8.read_text(encoding="utf-8")
        n_origin = sum(1 for c in t_b.calls if c == ("send", "clear_data_for_origin"))
        check("g8_on_hard_clear_attempted_all_calls", n_origin == 4 and ("send", "clear_cookies") in t_b.calls
              and sum(1 for c in t_b.calls if c == ("send", "clear_browser_cookies")) == 2, t_b.calls)
        check("g8_on_cdp_failures_swallowed_and_logged", r_b is True and R8._SIGNOUT_INCOMPLETE is False
              and "hard clear: clear_data_for_origin https://login.target.com failed" in txt8)
        check("g8_on_reverify_logged", "hard clear (reason=still_has_session) -> SIGNED OUT" in txt8 and "sut=none" in txt8 and "href=" in txt8)
        # on, still sessioned after the hard clear: incomplete flag, False, no raise
        t_c = _T8Tab([True, True])
        r_c = _aio.run(R8.full_signout(t_c))
        check("g8_on_still_sessioned_marks_incomplete", r_c is False and R8._SIGNOUT_INCOMPLETE is True
              and "hard clear (reason=still_has_session) -> STILL HAS SESSION" in _log8.read_text(encoding="utf-8"))
        # the caller: probe "signout-incomplete" runs after full_signout and BEFORE login() navigates, login still proceeds
        src8 = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
        i_so = src8.index("            await full_signout(tab)\n            if _SIGNOUT_INCOMPLETE:")
        i_pr = src8.index('await _stall_probe(tab, "signout-incomplete")', i_so)
        i_lg = src8.index("ok = await login(tab, acc[\"username\"]", i_so)
        # H3 (deliberate): the only abort is the px_wall one, and only under TARGET_LOGIN_CLASSIFY
        check("g8_probe_before_login_and_no_abort", i_so < i_pr < i_lg and src8[i_so:i_lg].count("break") == 1
              and "_classify_on() and _LAST_FAIL_KIND == \"px_wall\"" in src8[i_so:i_lg])
        # login() still runs its username search after the probe (fake login path): probe label is accepted and never raises
        R8._find_input = lambda *a, **k: _ne(None)
        t_d = _T8Tab([True, True])
        t_d.evaluate = lambda js, *a, **k: _ne(None)
        _aio.run(R8._stall_probe(t_d, "signout-incomplete"))
        check("g8_probe_label_never_raises_on_empty_page", True)
    finally:
        _aio.sleep, R8._find_input, R8._export_cookies = _rs8, _re_find8, _re_exp
        os.environ.pop("RELOGIN_SIGNOUT_HARD", None)

    # ================= 12-13 fix round: H1..H9 =================
    import asyncio as _hio
    import re as _hre
    import subprocess as _hsub
    import types as _htypes
    from datetime import datetime as _hdt

    def _hiso(t):
        return _hdt.fromtimestamp(t).isoformat(timespec="seconds")

    def _hst():
        return json.loads(EA.STATE.read_text(encoding="utf-8")) if EA.STATE.exists() else {}

    # ---- H1: UNTYPED cap 0 = untyped accounting OFF (not "refuse every login") ----
    os.environ["TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H"] = "0"
    try:
        e = Env(("member", "guest", "member"))
        EA.save_json(EA.STATE, {})
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
        check("h1_cap0_guest_login_runs", len(f.calls) == 1 and v["business"] == "member"
              and not any("untyped" in m for m in msgs), (f.calls, v, msgs))
        e = Env(("member", "guest", "member"))
        EA.save_json(EA.STATE, {})
        f = Fake(e, {"business": ["untyped", "untyped"]})
        v, _, msgs = run_repair(e, f)
        st = _hst()
        check("h1_cap0_untyped_attempt_counts_as_typed", len(f.calls) == 2 and not st.get(AM.UNTYPED_KEY)
              and len((st.get(AM.ATTEMPTS_KEY) or {}).get("business", [])) == 2
              and st.get("last_forced_login", {}).get("business") and not any("untyped" in m for m in msgs), (st, msgs))
        # the typed cap (2 / 6 h) is now full exactly as before 12-13: a third login is refused by the TYPED cap
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
        check("h1_cap0_typed_cap_full_blocks_third", f.calls == [] and any("forced-login cap reached" in m for m in msgs), (f.calls, msgs))
        # the log scan: a typed=0 username_typed=0 call counts again, and so does external_login_ts
        e = Env(("member", "guest", "member"))
        t0 = time.time() - 600
        (e.d / "logs" / "relogin.log").write_text(
            f"{_hiso(t0)} [ACCOUNT] business: attempt 1/3\n"
            f"{_hiso(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall\n", encoding="utf-8")
        check("h1_cap0_log_untyped_group_counts", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1
              and EA.external_login_ts("business", time.time(), 6, e.d) > 0)
        os.environ["TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H"] = "4"
        check("h1_cap4_same_log_not_counted", AM.relogin_log_attempts("business", time.time(), root=e.d) == 0
              and EA.external_login_ts("business", time.time(), 6, e.d) == 0.0)
    finally:
        os.environ.pop("TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H", None)
    src_am = (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8")
    bat_h = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("h1_docs_say_0_is_accounting_off", "0 = untyped accounting OFF" in src_am and "0 = untyped accounting OFF" in bat_h
          and "no untyped page-open after the first" not in bat_h)

    # ---- H2: untyped = password not submitted AND email not typed ----
    os.environ["TARGET_ALLMEMBER_MAX_ATTEMPTS"] = "1"
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {})
    f = Fake(e, {"business": ["email_only"]})
    v, _, msgs = run_repair(e, f)
    st = _hst()
    check("h2_email_only_is_typed", not st.get(AM.UNTYPED_KEY) and len((st.get(AM.ATTEMPTS_KEY) or {}).get("business", [])) == 1
          and st.get("last_forced_login", {}).get("business"), st)
    check("h2_email_only_message_exact", any("the email was typed but the login never reached the password step" in m
                                              and "counts as a typed attempt" in m for m in msgs)
          and not any("nothing typed" in m for m in msgs), msgs)
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {})
    f = Fake(e, {"business": ["old_fx0"]})
    v, _, msgs = run_repair(e, f)
    st = _hst()
    check("h2_line_without_username_typed_is_typed", not st.get(AM.UNTYPED_KEY)
          and len((st.get(AM.ATTEMPTS_KEY) or {}).get("business", [])) == 1, st)
    os.environ.pop("TARGET_ALLMEMBER_MAX_ATTEMPTS")
    check("h2_result_from_output", AM.result_from_output("[RESULT] a: FX-1210 actual typed attempts=0 username_typed=0 kind=stall") == (0, 0)
          and AM.result_from_output("[RESULT] a: FX-1210 actual typed attempts=0 username_typed=1 kind=stall") == (0, 1)
          and AM.result_from_output("[RESULT] a: FX-1210 actual typed attempts=0 kind=stall") == (0, None)
          and AM.result_from_output("x") == (None, None))
    e = Env(("member", "guest", "member"))
    t0 = time.time() - 900

    def _hlog(lines):
        (e.d / "logs" / "relogin.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _hlog([f"{_hiso(t0)} [ACCOUNT] business: attempt 1/3",
           f"{_hiso(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=1 kind=stall"])
    check("h2_log_email_only_counts_typed", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1
          and EA.external_login_ts("business", time.time(), 6, e.d) > 0)
    _hlog([f"{_hiso(t0)} [ACCOUNT] business: attempt 1/3",
           f"{_hiso(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 kind=stall"])
    check("h2_log_line_without_username_typed_counts_typed", AM.relogin_log_attempts("business", time.time(), root=e.d) == 1)
    _hlog([f"{_hiso(t0)} [ACCOUNT] business: attempt 1/3",
           f"{_hiso(t0 + 30)} [RESULT] business: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h2_log_both_zero_still_untyped", AM.relogin_log_attempts("business", time.time(), root=e.d) == 0)

    # ---- H3: signout-incomplete is information; px there ends the attempt; _kind_from decides from rc first ----
    check("h3_kind_from_rc1_ignores_text", AM._kind_from(1, "[LOGIN] FAILKIND signout-incomplete=needs_code\n") == "")
    check("h3_kind_from_rc124_skips_signout_incomplete",
          AM._kind_from(124, "[LOGIN] FAILKIND signout-incomplete=px_wall\n[LOGIN] FAILKIND post-password=stall\n") == ""
          and AM._kind_from(124, "[LOGIN] FAILKIND signout-incomplete=needs_code\n") == ""
          and AM._kind_from(124, "[LOGIN] FAILKIND post-password=needs_code\n") == "needs_code"
          and AM._kind_from(None, "[LOGIN] FAILKIND post-password=px_wall\n") == "px_wall")
    check("h3_kind_from_rc5_rc4_unchanged", AM._kind_from(5, "") == "px_wall" and AM._kind_from(4, "") == "needs_code")

    import importlib.util as _hiu
    _hspec = _hiu.spec_from_file_location("relogin_one_h3", str(ROOT / "relogin_one.py"))
    RH = _hiu.module_from_spec(_hspec)       # a FRESH copy: the d8 block above leaves R8.relogin_account faked
    _hspec.loader.exec_module(RH)
    _h_saved = (RH.ROOT, RH._LOGFILE, RH._clear_boot_skip, RH._write_session, RH._export_cookies, RH.build_identity,
                RH.apply_identity, RH._find_input, _hio.sleep, sys.modules.get("src.session.fp_chromium"))
    import zendriver as _huc
    _h_saved_uc = (_huc.start, _huc.Config)
    _h_tmp = Path(tempfile.mkdtemp(prefix="allm_h3_"))
    _fp = _htypes.ModuleType("src.session.fp_chromium")
    _fp.login_overrides = lambda acc_id, tz=None: (None, [])
    _fp.login_profile_dir = lambda base, acc_id=None: base
    _real_hsleep = _hio.sleep

    async def _hns(*a, **k):
        await _real_hsleep(0)

    async def _hexp(tab):
        return []

    async def _hai(tab, ident):
        return None

    class _HEl:
        def __init__(self, tab, kind):
            self.tab, self.kind = tab, kind

        async def click(self):
            pass

        async def send_keys(self, ch):
            self.tab.typed[self.kind] = self.tab.typed.get(self.kind, "") + ch

    class _HTab:
        """username -> password -> submitted. seq = successive /account loads (True = still sessioned)."""
        def __init__(self, seq, infos, login_page="form"):
            self.seq, self.infos, self.login_page = list(seq), list(infos), login_page
            self.url, self.state, self.typed, self.calls, self.browser = "", "none", {}, [], None

        async def get(self, u):
            self.calls.append(("get", u))
            if u.endswith("/account"):
                stay = self.seq.pop(0) if self.seq else False
                self.url = "https://www.target.com/account" if stay else "https://www.target.com/login?client_id=x"
            elif "/login" in u:
                self.url = u
                self.state = "username" if self.login_page == "form" else "none"
            else:
                self.url = u

        async def evaluate(self, js, *a, **k):
            if "cookieNames" in js:
                return self.infos.pop(0) if self.infos else _H_STALL
            if "location.href" in js:
                return self.url
            if "requestSubmit" in js:
                if self.state == "username":
                    self.state = "password"
                elif self.state == "password":
                    self.state = "submitted"
                return True
            if "button[type=submit]" in js and "disabled" in js:
                return True
            if "keepMeSignedIn" in js:
                return "checked"
            if "innerText" in js and "otp" in js:
                return {"text": "Something went wrong. Please try again.", "title": "Target", "px": False, "otp": False}
            return None

        async def send(self, cmd):
            d = next(cmd)
            return [] if d.get("method") == "Storage.getCookies" else None

        async def select(self, sel, timeout=1):
            return None

        async def save_screenshot(self, path):
            return None

    async def _hfind(tab, selectors, timeout=4):
        sj = " ".join(selectors)
        if "password" in sj and "username" not in sj:
            return _HEl(tab, "password") if tab.state == "password" else None
        if tab.state == "username":
            return _HEl(tab, "username")
        return None

    class _HBrowser:
        def __init__(self, tab):
            self.tabs = [tab]
            tab.browser = self

        async def stop(self):
            pass

    def _h_info(text, px=False, otp=False):
        return {"url": "https://www.target.com/account", "title": "Target", "alerts": [], "headings": [], "inputs": [],
                "buttons": [], "px": px, "otp": otp, "pxEl": 0, "pxFrame": 0, "frames": 0, "ready": "complete",
                "bodyLen": len(text), "cookieNames": [], "cookieNameless": 0, "text": text}
    _H_STALL = _h_info("Hi, Eric. Account Orders")
    _H_CODE = _h_info("We sent a verification code to your phone. Enter the code")
    _H_PX = _h_info("Press & Hold to confirm you are a human", px=True)

    def _h_run(tab, env):
        for k in ("RELOGIN_SIGNOUT_HARD", "TARGET_LOGIN_CLASSIFY", "RELOGIN_MAX_ATTEMPTS"):
            os.environ.pop(k, None)
        os.environ.update(env)
        RH._FAIL_KIND.clear()
        if RH._LOGFILE.exists():
            RH._LOGFILE.unlink()

        async def _start(cfg):
            return _HBrowser(tab)
        _huc.start = _start
        _huc.Config = lambda **kw: _htypes.SimpleNamespace(**kw)
        acc = {"account_id": "primary", "username": "someone@example.invalid", "password": "Pw-secret-123",
               "profile_dir": "prof", "session_path": "target.json", "timezone": "America/Chicago", "proxy_url": ""}
        ok = _hio.run(RH.relogin_account(acc, force=True))
        rc = 0 if ok else ({"needs_code": 4, "px_wall": 5}.get(next(iter(RH._FAIL_KIND.values())), 1) if RH._FAIL_KIND else 1)
        out = "\n".join(ln.split(" ", 1)[1] for ln in RH._LOGFILE.read_text(encoding="utf-8").splitlines())
        return ok, rc, out

    try:
        sys.modules["src.session.fp_chromium"] = _fp
        RH.ROOT, RH._LOGFILE = _h_tmp, _h_tmp / "relogin.log"
        RH._clear_boot_skip = lambda a: None
        RH._write_session = lambda p, c, i: None
        RH._export_cookies = _hexp
        RH.build_identity = lambda acc_id, timezone=None: {"timezone": "America/Chicago", "account_id": acc_id}
        RH.apply_identity = _hai
        RH._find_input = _hfind
        _hio.sleep = _hns
        GATE_H = {"RELOGIN_SIGNOUT_HARD": "1", "TARGET_LOGIN_CLASSIFY": "1", "RELOGIN_MAX_ATTEMPTS": "1"}
        # (a) px at signout-incomplete, classify on: nothing typed, no login page opened, exit 5, FX line says px_wall
        t_px = _HTab([True, True, False], [_H_PX])
        ok, rc, out = _h_run(t_px, GATE_H)
        check("h3_px_at_signout_incomplete_ends_attempt_rc5", ok is False and rc == 5 and not t_px.typed
              and not any(c[0] == "get" and "/login" in c[1] for c in t_px.calls)
              and "FX-1210 actual typed attempts=0 username_typed=0 kind=px_wall" in out, (rc, t_px.typed, out[-600:]))
        check("h3_px_at_signout_incomplete_gate_reads_px", AM._kind_from(rc, out) == "px_wall"
              and "FAILKIND signout-incomplete" not in out and "[STALL] signout-incomplete kind=px_wall" in out, out[-600:])
        # (b) classify OFF: behaves as today -- proceeds to login() and types
        t_px0 = _HTab([True, True, False], [_H_PX])
        ok, rc, out = _h_run(t_px0, {"RELOGIN_SIGNOUT_HARD": "1", "RELOGIN_MAX_ATTEMPTS": "1"})
        check("h3_px_classify_off_proceeds_to_login", "username" in t_px0.typed and "FAILKIND" not in out, (t_px0.typed, out[-400:]))
        # (c) needs_code at signout-incomplete, then an ordinary typed failure: info only, never a verdict
        t_c = _HTab([True, True, False], [_H_CODE])
        ok, rc, out = _h_run(t_c, GATE_H)
        check("h3_needs_code_at_signout_incomplete_is_info_only", ok is False and rc == 1 and "password" in t_c.typed
              and AM._kind_from(rc, out) == "" and "FAILKIND signout-incomplete" not in out
              and "[STALL] signout-incomplete kind=needs_code" in out, (rc, out[-600:]))
        # (d) same text, but pretend the run was killed (rc 124): the signout-incomplete line still gives no verdict
        check("h3_killed_run_signout_incomplete_text_no_verdict", AM._kind_from(124, out) == "", out[-300:])

        # (e) a real post-password code page after a clean sign-out is still rc 4
        class _HTabCode(_HTab):
            async def evaluate(self, js, *a, **k):
                if "innerText" in js and "otp" in js:
                    return {"text": "Enter the code we sent", "title": "Target", "px": False, "otp": True}
                return await super().evaluate(js, *a, **k)
        t_e = _HTabCode([False, False], [])
        ok, rc, out = _h_run(t_e, GATE_H)
        check("h3_real_post_password_code_still_rc4", rc == 4 and AM._kind_from(rc, out) == "needs_code", (rc, out[-400:]))
    finally:
        (RH.ROOT, RH._LOGFILE, RH._clear_boot_skip, RH._write_session, RH._export_cookies, RH.build_identity,
         RH.apply_identity, RH._find_input, _hio.sleep, _fpm) = _h_saved
        if _fpm is None:
            sys.modules.pop("src.session.fp_chromium", None)
        else:
            sys.modules["src.session.fp_chromium"] = _fpm
        _huc.start, _huc.Config = _h_saved_uc
        for _k in ("RELOGIN_SIGNOUT_HARD", "TARGET_LOGIN_CLASSIFY", "RELOGIN_MAX_ATTEMPTS"):
            os.environ.pop(_k, None)

    # ---- H4: arming truthfulness (comments) ----
    man_h = (ROOT / "tests" / "test_armed_manifest_1018.py").read_text(encoding="utf-8")
    check("h4_bat_comment_true", "from ensure_armed.LOGIN_ENV" not in bat_h
          and "deliberately not in ensure_armed.LOGIN_ENV" in bat_h and "ensure_armed's scheduled forced logins" in bat_h)
    check("h4_manifest_comment_true", "also in ensure_armed.LOGIN_ENV" not in man_h
          and "ensure_armed's scheduled forced logins do NOT" in man_h)
    check("h4_not_in_login_env", "RELOGIN_SIGNOUT_HARD" not in EA.LOGIN_ENV)

    # ---- H5: the two new awaits are bounded ----
    class _T5(_T8Tab):
        def __init__(self, sessioned, hang):
            super().__init__(sessioned)
            self.hang, self.n_ls, self.n_acc = hang, 0, 0

        async def get(self, u):
            if u.endswith("/account"):
                self.n_acc += 1
                if self.hang == "get2" and self.n_acc == 2:
                    await _hio.Event().wait()
            await super().get(u)

        async def evaluate(self, js, *a, **k):
            if "localStorage.clear" in js:
                self.n_ls += 1
                if self.hang == "ls2" and self.n_ls == 2:
                    await _hio.Event().wait()
            return await super().evaluate(js, *a, **k)

    _real_wf, _h_req = _hio.wait_for, []

    async def _scaled_wf(c, timeout=None):
        _h_req.append(timeout)
        return await _real_wf(c, timeout=(timeout or 0) / 1000.0)
    R8._LOGFILE = Path(tempfile.mkdtemp(prefix="allm_h5_")) / "relogin.log"
    _rs5, _re5 = _hio.sleep, R8._export_cookies

    async def _ns5(*a, **k):
        return None

    async def _ne5(tab):
        return []
    _hio.sleep, R8._export_cookies = _ns5, _ne5
    os.environ["RELOGIN_SIGNOUT_HARD"] = "1"
    try:
        for hang, want_t in (("ls2", 8), ("get2", 20)):
            _h_req.clear()
            _hio.wait_for = _scaled_wf
            try:
                r5 = _hio.run(_real_wf(R8.full_signout(_T5([True, True], hang)), timeout=5))
                done = True
            except _hio.TimeoutError:
                r5, done = None, False
            finally:
                _hio.wait_for = _real_wf
            if hang == "ls2":
                check("h5_localstorage_clear_bounded_8s", done and want_t in _h_req and r5 is False and R8._SIGNOUT_INCOMPLETE is True, (done, _h_req, r5))
            else:
                txt5 = R8._LOGFILE.read_text(encoding="utf-8")
                check("h5_second_account_get_bounded_20s_degrades_to_still_has_session",
                      done and want_t in _h_req and r5 is False and R8._SIGNOUT_INCOMPLETE is True
                      and "STILL HAS SESSION" in txt5.splitlines()[-1] and "nav=timeout" in txt5.splitlines()[-1], (done, _h_req, r5, txt5[-300:]))
    finally:
        _hio.wait_for = _real_wf
        _hio.sleep, R8._export_cookies = _rs5, _re5
        os.environ.pop("RELOGIN_SIGNOUT_HARD", None)

    # ---- H6: relogin.log call identity ----
    e = Env(("member", "guest", "member"))
    t0 = time.time() - 3600

    def _hlog6(lines):
        (e.d / "logs" / "relogin.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    A6 = [f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3", f"{_hiso(t0 + 40)} [ACCOUNT] primary: attempt 2/3",
          f"{_hiso(t0 + 80)} [ACCOUNT] primary: attempt 3/3",
          f"{_hiso(t0 + 120)} [RESULT] primary: NOT logged in X (after 3 attempts)"]
    B_FX = f"{_hiso(t0 + 1840)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"
    _hlog6(A6 + [B_FX])
    check("h6_lost_attempt_line_does_not_zero_earlier_call", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 3,
          AM.relogin_log_attempts("primary", time.time(), root=e.d))
    _hlog6(A6 + [f"{_hiso(t0 + 1800)} [ACCOUNT] primary: attempt 1/3", B_FX])
    check("h6_intact_untyped_call_after_typed_call", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 3)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 100)} [ACCOUNT] === primary | pri***@example.invalid | profile=x",
            f"{_hiso(t0 + 130)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_account_header_closes_group", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 1)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 20)} [ACCOUNT] === business | bus***@example.invalid | profile=x",
            f"{_hiso(t0 + 30)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_other_account_header_does_not_close", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 0)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 20)} [RESULT] primary: NOT logged in X (after 3 attempts)",
            f"{_hiso(t0 + 20)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_fx_right_after_non_fx_result_pairs", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 0)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 20)} [RESULT] primary: LOGGED IN ok",
            f"{_hiso(t0 + 25)} [SAVE] primary: saved",
            f"{_hiso(t0 + 60)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_non_fx_result_closes_group", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 1)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 699)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    a_ok = AM.relogin_log_attempts("primary", time.time(), root=e.d) == 0
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 701)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_700s_pairing_window", a_ok and AM.relogin_log_attempts("primary", time.time(), root=e.d) == 1)
    _hlog6([f"{_hiso(t0 + 5)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_orphan_fx_ignored", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 0
          and EA.relogin_groups(e.d / "logs" / "relogin.log", "primary") == [])
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            f"{_hiso(t0 + 20)} [RESULT] primary: NOT logged in X",
            f"{_hiso(t0 + 900)} [RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_stale_fx_after_non_fx_result_not_paired", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 1)
    _hlog6([f"{_hiso(t0)} [ACCOUNT] primary: attempt 1/3",
            "[RESULT] primary: FX-1210 actual typed attempts=0 username_typed=0 kind=stall"])
    check("h6_unparsable_timestamp_stays_typed", AM.relogin_log_attempts("primary", time.time(), root=e.d) == 1)

    # ---- H7: record_untyped restores the stamp only when it is still this attempt's own, prior read under the lock ----
    os.environ["TARGET_ALLMEMBER_MAX_ATTEMPTS"] = "1"
    for P in (0.0, time.time() - 5 * 3600):
        e = Env(("member", "guest", "member"))
        EA.save_json(EA.STATE, {"last_forced_login": {"business": P}} if P else {})
        real_ac, fired, E7 = AM.attempt_count, {"n": 0}, {}

        def _ac(state, acct, now, window_h=AM.WINDOW_H, ext_root=None):
            if fired["n"] == 0:
                fired["n"] = 1
                E7["t"] = now - 2.0
                E7["r"] = EA.persist_stamp(acct, E7["t"], gap_h=None)
            return real_ac(state, acct, now, window_h, ext_root)
        AM.attempt_count = _ac
        try:
            f = Fake(e, {"business": ["untyped"]})
            v, _, msgs = run_repair(e, f)
        finally:
            AM.attempt_count = real_ac
        lf = (_hst().get("last_forced_login") or {}).get("business")
        check(f"h7_toctou_stamp_written_between_is_kept_P{'0' if not P else '5h'}",
              E7.get("r") == "ok" and lf is not None and abs(lf - E7["t"]) < 1e-6, (E7, lf))
    os.environ.pop("TARGET_ALLMEMBER_MAX_ATTEMPTS")
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {})
    t7 = time.time()
    po = {}
    check("h7_persist_attempt_ok", AM.persist_attempt("business", t7, cap=2, ext_root=e.d, prior_out=po) == "ok" and po.get("prior_stamp") == 0.0, po)
    AM.PRIOR_STAMP[("business", t7)] = po["prior_stamp"]
    later = t7 + 1.5
    EA.persist_stamp("business", later, gap_h=None)
    check("h7_record_untyped_ok", AM.record_untyped("business", t7) is True)
    st = _hst()
    check("h7_later_stamp_not_rolled_back", abs(st["last_forced_login"]["business"] - later) < 1e-6
          and st[AM.UNTYPED_KEY]["business"] == [t7] and not [x for x in st[AM.ATTEMPTS_KEY]["business"] if abs(x - t7) < 1e-6], st)
    e = Env(("member", "guest", "member"))
    P7 = time.time() - 4 * 3600
    EA.save_json(EA.STATE, {"last_forced_login": {"business": P7}})
    t7 = time.time()
    po = {}
    AM.persist_attempt("business", t7, cap=2, ext_root=e.d, prior_out=po)
    AM.PRIOR_STAMP[("business", t7)] = po["prior_stamp"]
    AM.record_untyped("business", t7)
    check("h7_own_stamp_rolled_back_to_prior", abs(_hst()["last_forced_login"]["business"] - P7) < 1e-6 and abs(po["prior_stamp"] - P7) < 1e-6)
    check("h7_no_unlocked_prior_read", "prior_stamp = float(ea._stamps(state)" not in src_am)

    # ---- H8: malformed all_member_untyped = cap reached ----
    for i, bad in enumerate(({"business": ["a", "b", "c", "d", "e"]}, {"business": "xxxxx"}, ["not a dict"], {"business": {"1": 1}},
                             {"business": [1, None]}, {"business": [True]}, {"business": 7})):
        e = Env(("member", "guest", "member"))
        EA.save_json(EA.STATE, {AM.UNTYPED_KEY: bad})
        f = Fake(e, {"business": ["ok"]})
        v, _, msgs = run_repair(e, f)
        check(f"h8_malformed_fails_closed_{i}", f.calls == [] and v["business"] == "login_failed"
              and any("untyped record malformed" in m and "fail closed" in m for m in msgs), (bad, f.calls, v, msgs))
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: {"alt-1": "garbage", "business": [time.time() - 100]}})
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    check("h8_other_accounts_garbage_and_valid_record_ok", len(f.calls) == 1 and v["business"] == "member", (f.calls, msgs))
    os.environ["TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H"] = "0"
    e = Env(("member", "guest", "member"))
    EA.save_json(EA.STATE, {AM.UNTYPED_KEY: ["not a dict"]})
    f = Fake(e, {"business": ["ok"]})
    v, _, msgs = run_repair(e, f)
    os.environ.pop("TARGET_ALLMEMBER_UNTYPED_CAP_PER_6H")
    check("h8_cap0_ignores_the_record", len(f.calls) == 1 and v["business"] == "member", (f.calls, msgs))

    # ---- H9: probe cookie names only from entries with '=' ; count of nameless ----
    src9 = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
    m9 = _hre.search(r"(cookieNames: \(\(\) => .*?\)\(\)),\n\s*(cookieNameless: \(\(\) => .*?\)\(\)),", src9)
    check("h9_js_found", bool(m9))
    node = None
    for cand in ("node", r"C:\Program Files\nodejs\node.exe"):
        try:
            if _hsub.run([cand, "-v"], capture_output=True, timeout=10).returncode == 0:
                node = cand
                break
        except Exception:
            pass
    if m9 and node:
        js = ("const document={cookie:'login-session=abc; novalue; =x; px_foo=1; other=2; sessionless;  '};"
              "const o={" + m9.group(1) + "," + m9.group(2) + "}; console.log(JSON.stringify(o));")
        r9 = _hsub.run([node, "-e", js], capture_output=True, text=True, timeout=20)
        o9 = json.loads(r9.stdout.strip() or "{}")
        check("h9_names_only_from_entries_with_equals", o9.get("cookieNames") == ["login-session", "px_foo"]
              and o9.get("cookieNameless") == 3, (r9.stdout, r9.stderr[:200]))
    else:
        check("h9_node_missing_source_check_only", "indexOf('=') > 0" in src9 and "cookieNameless" in src9)
    R8._LOGFILE = Path(tempfile.mkdtemp(prefix="allm_h9_")) / "relogin.log"

    class _T9(_T8Tab):
        async def evaluate(self, js, *a, **k):
            if "cookieNames" in js:
                return {"url": "https://x/", "title": "t", "alerts": [], "headings": [], "inputs": [], "buttons": [], "px": False,
                        "cookieNames": ["login-session"], "cookieNameless": 2, "text": "hi"}
            return None

        async def save_screenshot(self, p):
            return None
    _hio.run(R8._stall_probe(_T9([True]), "signout-incomplete"))
    txt9 = R8._LOGFILE.read_text(encoding="utf-8")
    check("h9_probe_logs_nameless_count", "cookie_nameless=2" in txt9 and "cookie_names(non-HttpOnly, filtered)=['login-session']" in txt9, txt9)
    check("h9_probe_signout_incomplete_tag_not_failkind", "FAILKIND" not in txt9 and "[STALL] signout-incomplete kind=stall" in txt9, txt9)

    print(f"\n===== ALLMEMBER 1210: {len(PASSED)} passed, {len(FAILED)} failed =====")
    if FAILED:
        print("FAILED: " + ", ".join(FAILED))
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
