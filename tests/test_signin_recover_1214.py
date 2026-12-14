"""FX-1214-ENTRY offline test: RELOGIN_SIGNIN_RECOVER gates an untyped recovery ladder for a bounced sign-in page.
No browser, no network: the tab, the page helpers and the clock are fakes."""
import asyncio
import os
import re
import sys
import time as _time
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


class El:
    def __init__(self, css):
        self.css, self.typed = css, 0


class Tab:
    """Model of the measured behaviour: the sign-in URL shows the username field only when the browser holds the
    login-session cookie (`session`); /account and the flyout button create it (unless told to fail)."""
    def __init__(self, account_ok=True, flyout_ok=True, reopen_ok=True, has_button=True, raise_on=(), px=False,
                 session=False):
        self.account_ok, self.flyout_ok, self.reopen_ok, self.has_button = account_ok, flyout_ok, reopen_ok, has_button
        self.raise_on, self.px, self.session = raise_on, px, session
        self.page, self.gets, self.clicks, self.finds = "blank", [], 0, []

    async def get(self, url):
        key = "account" if url.endswith("/account") else ("signin" if "/login?" in url else url)
        self.gets.append(key)
        if key in self.raise_on:
            raise RuntimeError("nav failed")
        if key == "account":
            self.session = self.session or self.account_ok
            self.page = "login" if self.account_ok else "home"
        elif key == "signin":
            self.page = "login" if (self.session and (self.reopen_ok or len(self.gets) == 1)) else "home"

    async def evaluate(self, js, *a, **k):
        if "px-captcha" in js:
            return self.px
        return "https://www.target.com/" + ("login" if self.page == "login" else "")


class Clock:
    t = 0.0

    @classmethod
    def monotonic(cls):
        return cls.t


def patch():
    async def find_input(t, selectors, timeout=4):
        t.finds.append(selectors[0])
        Clock.t += 0.2
        return El(selectors[0]) if (t.page == "login" and selectors[0] == R._USER_CSS_FIRST) else None

    async def click(t, *texts):
        if not t.has_button or t.page != "home":
            return False
        t.clicks += 1
        if t.flyout_ok:
            t.session, t.page = True, "login"
        return True

    async def fast_sleep(s):
        Clock.t += float(s)
    R._find_input, R._click_button_by_text = find_input, click
    R.asyncio.sleep = fast_sleep

    class _T:
        monotonic = staticmethod(Clock.monotonic)
        time = staticmethod(_time.time)
    R.time = _T


def recover(tab):
    tab.page = "home"       # the bounced state
    Clock.t = 0.0
    return asyncio.run(R._recover_signin_entry(tab))


def main():
    real_sleep, real_time = asyncio.sleep, R.time
    logs = []
    R.log = lambda step, msg: logs.append(f"[{step}] {msg}")
    patch()
    try:
        t = Tab()
        el = recover(t)
        check("account_rung_then_normal_url_reopened", isinstance(el, El) and t.gets == ["account", "signin"] and t.clicks == 0)
        check("logs_found_and_reopened", any("recover account: username field FOUND" in x for x in logs)
              and any("normal sign-in URL reopened, username field FOUND" in x for x in logs))
        t = Tab(account_ok=False)
        el = recover(t)
        check("account_fails_flyout_recovers_and_reopens", isinstance(el, El) and t.gets == ["account", "signin"] and t.clicks == 1)
        t = Tab(raise_on=("account",))
        el = recover(t)
        check("nav_error_goes_on_to_flyout", isinstance(el, El) and t.clicks == 1 and t.gets == ["account", "signin"])
        logs.clear()
        t = Tab(reopen_ok=False)
        el = recover(t)
        check("reopen_bounce_uses_the_rung_page", isinstance(el, El) and t.gets == ["account", "signin", "account"]
              and any("using the page the account step opened" in x for x in logs))
        t = Tab(account_ok=False, flyout_ok=False)
        check("all_fail_returns_none", recover(t) is None and t.gets == ["account"] and t.clicks == 1)
        check("worst_case_under_two_minutes_of_page_time", Clock.t < 120)
        t = Tab(account_ok=False, has_button=False)
        check("no_button_returns_none", recover(t) is None and t.clicks == 0)
        logs.clear()
        t = Tab(px=True)
        check("px_page_is_not_touched", recover(t) is None and t.gets == [] and t.clicks == 0
              and any("PX challenge" in x for x in logs))
        check("ladder_never_touched_the_typing_counters", R._USERNAME_TYPED == 0 and R._PW_SUBMITTED == 0)

        # _poll_username: wall clock bound and the old selector preference
        t = Tab(); t.page = "home"; Clock.t = 0.0
        check("poll_missing_returns_none_inside_its_bound", asyncio.run(R._poll_username(t, 8)) is None and 8 <= Clock.t < 10)
        check("poll_tries_name_username_first", t.finds[0] == R._USER_CSS_FIRST and t.finds[1] == R._USER_CSS_REST)
        old5 = ['input[name="username"]', 'input#username', 'input[type="email"]', 'input[autocomplete="username"]', 'input[name="email"]']
        check("poll_selectors_are_the_old_five", sorted(x.strip() for x in (R._USER_CSS_FIRST + "," + R._USER_CSS_REST).split(",")) == sorted(old5))

        # login(): flag off never enters the ladder; flag on enters it only when the field is missing
        called, typed = [], []

        async def fake_recover(tab):
            called.append(1)
            return None

        async def no_probe(tab, label):
            return None

        class Reached(Exception):
            pass

        async def fake_type(el, value):
            typed.append((el.css, value))
            raise Reached()

        class ClickEl(El):
            async def click(self):
                return None
        real_recover = R._recover_signin_entry
        R._recover_signin_entry, R._stall_probe, R._type_humanish = fake_recover, no_probe, fake_type
        for raw in (None, "0", "", "true", "2"):
            if raw is None:
                os.environ.pop("RELOGIN_SIGNIN_RECOVER", None)
            else:
                os.environ["RELOGIN_SIGNIN_RECOVER"] = raw
            t = Tab(); called.clear()
            ok = asyncio.run(R.login(t, "e@x", "pw"))
            check(f"login_flag_{raw!r}_off_no_ladder", ok is False and called == [] and t.gets == ["signin"])
        os.environ["RELOGIN_SIGNIN_RECOVER"] = "1"
        t = Tab(); called.clear(); logs.clear()
        ok = asyncio.run(R.login(t, "e@x", "pw"))
        check("login_flag_on_bounce_enters_ladder_once", ok is False and called == [1])
        check("login_flag_on_failed_ladder_still_logs_not_found", any("username field NOT found" in x for x in logs))

        async def find_click(tb, selectors, timeout=4):
            return ClickEl(selectors[0]) if (tb.page == "login" and selectors[0] == R._USER_CSS_FIRST) else None
        R._find_input = find_click
        t = Tab(session=True); called.clear(); typed.clear()
        try:
            asyncio.run(R.login(t, "e@x", "pw"))
            reached = False
        except Reached:
            reached = True
        check("login_flag_on_field_present_types_into_name_username_no_ladder",
              reached and called == [] and typed == [(R._USER_CSS_FIRST, "e@x")] and t.gets == ["signin"])
        R._recover_signin_entry = real_recover
        os.environ.pop("RELOGIN_SIGNIN_RECOVER", None)
    finally:
        asyncio.sleep, R.time = real_sleep, real_time

    src = (ROOT / "relogin_one.py").read_text(encoding="utf-8")
    i = src.index("async def login(tab, email, password) -> bool:")
    body = src[i:i + 1600]
    check("flag_off_branch_keeps_the_old_five_selector_search",
          "else:" in body and "'input[autocomplete=\"username\"]', 'input[name=\"email\"]'), timeout=6)" in body)
    check("ladder_called_from_one_place", src.count("await _recover_signin_entry(tab)") == 1)
    ladder = src[src.index("async def _poll_username(tab, secs: float):"):i]
    check("ladder_source_has_no_typing_call", "send_keys" not in ladder and "_type_humanish" not in ladder and "_fill_verified" not in ladder)
    bat = (ROOT / "run_bot_with_nightly_restart.bat").read_text(encoding="utf-8", errors="replace")
    check("bat_arms_once", len(re.findall(r"(?m)^set RELOGIN_SIGNIN_RECOVER=1\s*$", bat)) == 1)
    am = (ROOT / "tools" / "ops" / "all_members.py").read_text(encoding="utf-8")
    check("gate_sets_flag", 'env.setdefault("RELOGIN_SIGNIN_RECOVER"' in am)
    sys.path.insert(0, str(ROOT / "tools" / "ops"))
    import ensure_armed as EA
    check("not_in_ensure_armed_login_env", "RELOGIN_SIGNIN_RECOVER" not in EA.LOGIN_ENV)
    print(f"===== {'OK' if not FAILS else 'FAILED'}: {len(FAILS)} failed {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
