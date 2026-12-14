"""FX-1214-PASSKEY offline test: RELOGIN_PASSKEY_SUPPRESS gates a CDP virtual authenticator on the login tab.
No browser, no network: the tab is a fake that records what it is sent."""
import asyncio
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
import relogin_one as R  # noqa: E402

FAILS = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


class Tab:
    def __init__(self, fail_at=None, hang=False):
        self.sent, self.fail_at, self.hang = [], fail_at, hang

    async def send(self, gen):
        req = next(gen)
        self.sent.append(req)
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail_at == len(self.sent):
            raise RuntimeError("cdp down")
        return None


def run(tab):
    return asyncio.run(R._suppress_passkey_dialog(tab, "acct"))


def main():
    logs = []
    R.log = lambda step, msg: logs.append(f"[{step}] {msg}")
    for raw in (None, "0", "", "true", "2", " 1x"):
        if raw is None:
            os.environ.pop("RELOGIN_PASSKEY_SUPPRESS", None)
        else:
            os.environ["RELOGIN_PASSKEY_SUPPRESS"] = raw
        t = Tab()
        check(f"off_{raw!r}_returns_false_and_sends_nothing", run(t) is False and t.sent == [] and logs == [])
    os.environ["RELOGIN_PASSKEY_SUPPRESS"] = "1"
    t = Tab()
    ok = run(t)
    check("on_returns_true", ok is True)
    check("on_sends_enable_then_add", [r["method"] for r in t.sent] == ["WebAuthn.enable", "WebAuthn.addVirtualAuthenticator"])
    check("on_enable_ui_false", t.sent[0]["params"].get("enableUI") is False)
    o = t.sent[1]["params"]["options"]
    check("on_internal_ctap2", o.get("protocol") == "ctap2" and o.get("transport") == "internal")
    check("on_never_simulates_presence", o.get("automaticPresenceSimulation") is False)
    check("on_caps_kept", o.get("hasResidentKey") is True and o.get("hasUserVerification") is True)
    check("on_logs_one_line", len(logs) == 1 and "PASSKEY dialog suppressed" in logs[0])
    for n in (1, 2):
        logs.clear()
        t = Tab(fail_at=n)
        check(f"cdp_error_at_{n}_returns_false_no_raise", run(t) is False and len(logs) == 1 and "FAILED" in logs[0])
    logs.clear()
    t = Tab(fail_at=2)
    run(t)
    check("add_failure_rolls_back_with_disable", [r["method"] for r in t.sent] == ["WebAuthn.enable", "WebAuthn.addVirtualAuthenticator", "WebAuthn.disable"]
          and "rolled back" in logs[0])
    logs.clear()
    t = Tab(fail_at=1)
    run(t)
    check("enable_failure_sends_no_disable", [r["method"] for r in t.sent] == ["WebAuthn.enable"] and "not applied" in logs[0])
    logs.clear()

    class Tab23(Tab):
        async def send(self, gen):
            req = next(gen)
            self.sent.append(req)
            if len(self.sent) >= 2:
                raise RuntimeError("cdp down")
    check("rollback_failure_is_logged_not_raised", run(Tab23()) is False and "ROLLBACK FAILED" in logs[0])
    logs.clear()
    for raw in (" 1", "1 ", "\t1\r\n"):
        os.environ["RELOGIN_PASSKEY_SUPPRESS"] = raw
        check(f"whitespace_{raw!r}_is_on", run(Tab()) is True)
    os.environ["RELOGIN_PASSKEY_SUPPRESS"] = "1"
    logs.clear()
    real_wait = asyncio.wait_for
    asyncio.wait_for = lambda aw, timeout: real_wait(aw, 0.05)
    try:
        check("hang_is_bounded_returns_false", run(Tab(hang=True)) is False and "TimeoutError" in logs[0])
    finally:
        asyncio.wait_for = real_wait
    os.environ.pop("RELOGIN_PASSKEY_SUPPRESS", None)
    src = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
    check("one_call_site", src.count("await _suppress_passkey_dialog(tab, acc_id)") == 1)
    i_tab = src.index('tab = browser.tabs[0] if browser.tabs else await browser.get("about:blank")')
    i_call = src.index("await _suppress_passkey_dialog(tab, acc_id)")
    i_ident = src.index("await apply_identity(tab, identity)")
    check("call_before_identity_and_any_navigation", i_tab < i_call < i_ident and "tab.get(" not in src[i_tab:i_call])
    bat = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("bat_arms_once", len(re.findall(r"(?m)^set RELOGIN_PASSKEY_SUPPRESS=1\s*$", bat)) == 1)
    am = (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8")
    check("gate_sets_flag", 'env.setdefault("RELOGIN_PASSKEY_SUPPRESS"' in am)
    sys.path.insert(0, str(ROOT / "tools" / "ops"))
    import ensure_armed as EA
    check("not_in_ensure_armed_login_env", "RELOGIN_PASSKEY_SUPPRESS" not in EA.LOGIN_ENV)
    print(f"===== {'OK' if not FAILS else 'FAILED'}: {len(FAILS)} failed {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
