#!/usr/bin/env python3
"""Perfect the single-account re-login cycle: COMPLETELY SIGN OUT -> RE-LOGIN with
the config email+password (matched pair, no remembered account) -> SAVE session.

Verbose, one step at a time, ONE run. Usage:
    python relogin_one.py <account_id>            # full live cycle
    python relogin_one.py <account_id> --dry      # show plan only, no browser

Reuses the harvester's proven primitives (cookie export, identity, selectors).
"""
from __future__ import annotations
import asyncio, os, platform, sys, time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from harvest_accounts import (
    load_accounts, DEFAULT_CONFIG, _export_cookies, _write_session,
    _find_input, _type_humanish, _click_button_by_text, AUTH_COOKIE_HINTS,
)
from src.session.account_identity import build_identity, apply_identity


def _clear_boot_skip(acc_id: str) -> None:
    """2026-10-05 FX-1005-BOOTSKIP: a REAL login (hand login, or a scripted login
    that passed) puts the account back in the fleet: drop its entry from
    state/boot_skip_accounts.json (written by app.py when Worker 1's boot login
    probe fails under TARGET_BOOT_SKIP_FAILED_W1=1; format and reader in
    src/purchasing/worker_pool.py). The validate-first "already logged in"
    pass does NOT clear it — that check also passes a guest session. Inline
    (no worker_pool import: it pulls in the whole purchasing package).
    Never raises."""
    try:
        import json
        path = Path(__file__).resolve().parent / "state" / "boot_skip_accounts.json"
        if not path.exists():
            return
        d = json.loads(path.read_text(encoding="utf-8"))
        acc = d.get("accounts") if isinstance(d, dict) else None
        if not isinstance(acc, dict) or acc_id not in acc:
            return
        acc.pop(acc_id, None)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"accounts": acc}, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        print(f"[BOOT_SKIP] {acc_id}: cleared from the boot skip list (real login)", flush=True)
    except Exception as e:
        print(f"[BOOT_SKIP] {acc_id}: could not clear the boot skip list ({e})", flush=True)

_LOGFILE = ROOT / "logs" / "relogin.log"


def log(step, msg):
    """Print to console AND append to logs/relogin.log so the login step is
    persisted for review (the wrapper runs this unattended before app.py)."""
    line = f"[{step}] {msg}"
    print(line, flush=True)
    try:
        _LOGFILE.parent.mkdir(exist_ok=True)
        with open(_LOGFILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {line}\n")
    except Exception:
        pass


async def _fill_verified(tab, css_selector, value) -> bool:
    """Read back the field value; if keystrokes didn't fully register (flaky —
    leaves the Continue/Sign-in button disabled), re-fill via the React-native
    value setter + input/change events so React state matches. Returns True if the
    field already held the value (no re-fill needed)."""
    import json as _j
    sel = _j.dumps(css_selector)
    val = _j.dumps(value)
    try:
        current = await tab.evaluate(f"(()=>{{const e=document.querySelector({sel});return e?e.value:null;}})()")
    except Exception:
        current = None
    if current == value:
        return True
    try:
        await tab.evaluate(
            f"(()=>{{const e=document.querySelector({sel}); if(!e) return false;"
            f"const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;"
            f"s.call(e,{val}); e.dispatchEvent(new Event('input',{{bubbles:true}}));"
            f"e.dispatchEvent(new Event('change',{{bubbles:true}})); return e.value==={val};}})()")
    except Exception:
        pass
    return False


def _start_validate_retries() -> int:
    """FX-1018-STARTVALIDATE: TARGET_START_VALIDATE_RETRIES (default 0 = one attempt, as
    before). Only an EXCEPTION during the /account check is retried. Non-int -> 0."""
    try:
        return max(0, int(str(os.environ.get("TARGET_START_VALIDATE_RETRIES", "0")).strip() or "0"))
    except Exception:
        return 0


def _safe_log(step, msg) -> None:
    """log() that can never raise (a logging failure must not change a validation result)."""
    try:
        log(step, msg)
    except Exception:
        pass


async def _on_account_page_loggedin(tab) -> bool:
    """True iff /account loads without redirecting to login (authoritative).

    2026-10-18 FX-1018-STARTVALIDATE: an exception (timeout / CDP / websocket / navigation
    error) used to return False exactly like a login redirect, so the start pass
    (force=False) fell into full_signout + typed logins on a healthy MEMBER account, and
    nothing logged which case happened. Now every False says why ([ACCOUNT] lines, path
    only -- never cookies / tokens / query strings), and TARGET_START_VALIDATE_RETRIES=N
    (default 0) retries ONLY the exception case, N more times, 2 s apart. A redirect to
    login stays False at once."""
    retries = _start_validate_retries()
    attempt = 0
    while True:
        try:
            await tab.get("https://www.target.com/account")
            await asyncio.sleep(3)
            url = (getattr(tab, 'url', '') or '').lower()
            ok = ('login' not in url and 'signin' not in url and '/account' in url)
            if not ok:
                try:
                    from urllib.parse import urlsplit
                    _path = urlsplit(url).path[:80]
                except Exception:
                    _path = "?"
                _safe_log("ACCOUNT", f"validation: not logged in (url path only, no query string) path={_path}")
            return ok
        except Exception as e:
            try:
                _etype = type(e).__name__
                _msg = repr(e)[:160]
            except Exception:
                _etype, _msg = "Exception", "?"
            _safe_log("ACCOUNT", f"validation error {_etype}: {_msg} -> treated as not logged in")
            if attempt >= retries:
                return False
            attempt += 1
            _safe_log("ACCOUNT", f"validation retry {attempt}/{retries} after {_etype}")
            try:
                await asyncio.sleep(2)
            except Exception:
                return False


# FX-1213-SIGNOUT (RELOGIN_SIGNOUT_HARD=1, default OFF = the pre-12-13 sequence exactly).
# 12-13 13:20 / 13:23: primary failed twice on "verify -> STILL HAS SESSION" then "username field NOT found".
# relogin.log: after SIGNED OUT the username field was missing 0 of 173 cycles; after STILL HAS SESSION 17 of 21.
_SIGNOUT_INCOMPLETE = False      # set by full_signout (flag on): still sessioned after the hard clear
_HARD_ORIGINS = ("https://www.target.com", "https://target.com", "https://gsp.target.com", "https://login.target.com")


# FX-1214-PASSKEY (RELOGIN_PASSKEY_SUPPRESS=1, default OFF = no CDP WebAuthn call at all).
# Target's sign-in page calls navigator.credentials.get(); Chrome hands that to Windows, which raises the
# "Windows Security / Choose a passkey" dialog (CredentialUIBroker.exe) over the login on every typed login.
# With the flag on, the login tab gets Chrome's virtual-authenticator environment plus ONE virtual platform
# authenticator that never simulates user presence: the request stays inside Chrome and stays PENDING, exactly
# as the unanswered Windows dialog leaves it, and the page still reads isUserVerifyingPlatformAuthenticatorAvailable
# = true / isConditionalMediationAvailable = true (MEASURED 2026-12-14 on example.com, scratch profile:
# flag off = 1 dialog, caps true/true, get() pending; this setup = 0 dialogs, caps true/true, get() pending;
# enable alone = caps false/false; presence simulation on = NotAllowedError in 1 ms). Never raises, bounded.
def _passkey_suppress_on() -> bool:
    return os.environ.get("RELOGIN_PASSKEY_SUPPRESS", "0").strip() == "1"


async def _suppress_passkey_dialog(tab, acc_id: str) -> bool:
    if not _passkey_suppress_on():
        return False
    enabled = False
    try:
        from zendriver import cdp as _cdp
        wa = _cdp.web_authn
        await asyncio.wait_for(tab.send(wa.enable(enable_ui=False)), timeout=5)
        enabled = True
        await asyncio.wait_for(tab.send(wa.add_virtual_authenticator(wa.VirtualAuthenticatorOptions(
            protocol=wa.AuthenticatorProtocol.CTAP2, transport=wa.AuthenticatorTransport.INTERNAL,
            has_resident_key=True, has_user_verification=True, is_user_verified=True,
            automatic_presence_simulation=False))), timeout=5)
        log("INIT", f"{acc_id}: PASSKEY dialog suppressed (virtual authenticator, no presence)")
        return True
    except Exception as e:          # incl. asyncio.TimeoutError; a cancellation still propagates
        # enable alone would leave the page reading "no passkey authenticator" (caps false/false): undo it, so a
        # failure ends in the flag-off state (the Windows dialog may show), never in a third one
        state = "not applied"
        if enabled:
            try:
                await asyncio.wait_for(tab.send(wa.disable()), timeout=5)
                state = "rolled back"
            except Exception:
                state = "ROLLBACK FAILED: page may read no passkey authenticator"
        log("INIT", f"{acc_id}: PASSKEY suppress FAILED ({type(e).__name__}; {state}) -- login continues")
        return False


def _signout_hard_on() -> bool:
    return os.environ.get("RELOGIN_SIGNOUT_HARD", "0").strip() == "1"


async def _hard_clear(tab) -> None:
    """Escalated clear. Every CDP call is wrapped on its own: one failing never aborts the rest."""
    try:
        import zendriver as uc
        cdp = uc.cdp
    except Exception as e:
        log("SIGNOUT", f"hard clear: zendriver unavailable: {e}")
        return
    calls = [(f"clear_data_for_origin {o}", (lambda o=o: cdp.storage.clear_data_for_origin(o, "all")))
             for o in _HARD_ORIGINS]
    calls.append(("network.clear_browser_cookies", lambda: cdp.network.clear_browser_cookies()))
    calls.append(("storage.clear_cookies", lambda: cdp.storage.clear_cookies()))
    for name, mk in calls:
        try:
            await asyncio.wait_for(tab.send(mk()), timeout=8)
        except Exception as e:
            log("SIGNOUT", f"hard clear: {name} failed: {type(e).__name__}: {str(e)[:80]}")
    try:
        await asyncio.wait_for(tab.evaluate("(()=>{try{localStorage.clear();sessionStorage.clear();}catch(e){}})()"), timeout=8)
    except Exception as e:
        log("SIGNOUT", f"hard clear: localStorage.clear failed: {type(e).__name__}")
    await asyncio.sleep(1.5)


async def _verify_signed_out(tab, hard: bool, bounded: bool = False):
    """(signed_out, line_suffix). Flag off: the url test alone, no extra call. Flag on: also the
    page's own location.href (tab.url can lag a redirect) and the token's sut claim (G = guest).
    bounded=True (the re-verify after the hard clear): the navigation gets 20 s; a hang or error reads as
    "STILL HAS SESSION" with nav=timeout/error, and the login goes on."""
    if bounded:
        try:
            await asyncio.wait_for(tab.get("https://www.target.com/account"), timeout=20)
        except Exception as e:
            return False, f" nav={'timeout' if isinstance(e, asyncio.TimeoutError) else type(e).__name__}"
    else:
        await tab.get("https://www.target.com/account")
    await asyncio.sleep(3)
    url = (getattr(tab, 'url', '') or '').lower()
    signed_out = ('login' in url or 'signin' in url)
    if not hard:
        return signed_out, ""
    extra = ""
    try:
        href = await asyncio.wait_for(tab.evaluate("String(location.href||'')"), timeout=5)
        h = str(href or "").lower()
        if 'login' in h or 'signin' in h:
            signed_out = True
        extra += f" href={_url_origin_path(href)}"
    except Exception:
        extra += " href=?"
    try:
        from harvest_accounts import _export_cookies
        from src.jar_guard import sut_of
        extra += f" sut={sut_of(await _export_cookies(tab)) or 'none'}"
    except Exception:
        extra += " sut=?"
    return signed_out, extra


async def full_signout(tab) -> bool:
    """Clear cookies + storage so NO account is remembered. Verify /account now
    redirects to the login (username-request) screen."""
    global _SIGNOUT_INCOMPLETE
    _SIGNOUT_INCOMPLETE = False
    hard = _signout_hard_on()
    log("SIGNOUT", "clearing cookies + storage...")
    try:
        await tab.get("https://www.target.com")
        await asyncio.sleep(2)
        try:
            await tab.evaluate("(()=>{try{localStorage.clear();sessionStorage.clear();}catch(e){}})()")
        except Exception:
            pass
        try:
            import zendriver as uc
            await tab.send(uc.cdp.network.clear_browser_cookies())
        except Exception as e:
            log("SIGNOUT", f"cookie clear warning: {e}")
        await asyncio.sleep(1.5)
    except Exception as e:
        log("SIGNOUT", f"warning: {e}")
    # Verify signed out: /account must redirect to login.
    try:
        signed_out, extra = await _verify_signed_out(tab, hard)
        log("SIGNOUT", f"verify: url={tab.url[:80]} -> {'SIGNED OUT' if signed_out else 'STILL HAS SESSION'}{extra}")
        if hard and not signed_out:
            await _hard_clear(tab)
            signed_out, extra = await _verify_signed_out(tab, hard, bounded=True)
            log("SIGNOUT", f"hard clear (reason=still_has_session) -> "
                           f"{'SIGNED OUT' if signed_out else 'STILL HAS SESSION'} url={tab.url[:80]}{extra}")
            _SIGNOUT_INCOMPLETE = not signed_out
        return signed_out
    except Exception as e:
        log("SIGNOUT", f"verify error: {e}")
        return False


async def _advance(tab, present_check, label) -> bool:
    """Click submit/continue robustly (native -> Enter -> JS), verifying we left
    the current screen via present_check() going False."""
    try:
        await tab.evaluate("""(()=>{const e=document.activeElement;
          if(e){['input','change','blur'].forEach(t=>e.dispatchEvent(new Event(t,{bubbles:true})));}})()""")
    except Exception:
        pass
    # Wait up to ~6s for the submit button to enable (disabled until React validates).
    for _ in range(12):
        en = await tab.evaluate("(()=>{const b=document.querySelector('button[type=submit]');"
                                "return b?!b.disabled:false;})()")
        if en:
            break
        await asyncio.sleep(0.5)
    await asyncio.sleep(0.3)
    # form.requestSubmit() is the reliable React submit (a coordinate .click() on
    # Target's button silently no-ops ~half the time). Try it first, then fallbacks.
    for method in ('requestsubmit', 'native', 'enter', 'js'):
        try:
            if method == 'requestsubmit':
                await tab.evaluate("(()=>{const b=document.querySelector('button[type=submit]');"
                                   "if(b&&b.form){b.form.requestSubmit(b);return true;}"
                                   "const f=document.querySelector('form');if(f){f.requestSubmit();return true;}return false;})()")
            elif method == 'native':
                b = await tab.select('button[type="submit"]', timeout=2)
                if b:
                    await b.click()
            elif method == 'enter':
                el = await tab.select('input[type="password"], input[type="email"], input[name="username"]', timeout=1)
                if el:
                    await el.send_keys("\r")
            else:
                await tab.evaluate("(()=>{const b=document.querySelector('button[type=submit]');if(b){b.click();return true;}return false;})()")
        except Exception:
            pass
        # Poll up to 6s for the screen to actually change.
        for _ in range(6):
            await asyncio.sleep(1)
            if not await present_check():
                log("LOGIN", f"{label} advanced via {method}")
                return True
    log("LOGIN", f"{label} did NOT advance")
    await _stall_probe(tab, label)
    return False


# FX-1210-ALLMEMBER: what is the page after a failed step? Pure classifier (offline-testable).
# 'needs_code' = a verification-code / device-challenge prompt (no TOTP secret is stored for any
# account, so a typed login can never pass it: do not retry), 'px_wall' = HUMAN/PerimeterX
# Press & Hold (a retry only deepens it, C-1018-32), 'stall' = anything else that did not advance.
_LAST_FAIL_KIND = ""
_USERNAME_TYPED = 0      # attempts in this run where the username was typed
_PW_SUBMITTED = 0        # attempts in this run where the PASSWORD was submitted (= typed login attempts)
_FAIL_KIND: dict = {}      # acct -> needs_code | px_wall (single-account exit codes 4 / 5)
_CODE_RX = None
_PX_RX = None


def _classify_info(info) -> str:
    """'needs_code' | 'px_wall' | 'stall' from the dict _stall_probe reads. Never raises."""
    global _CODE_RX, _PX_RX
    try:
        import re as _re
        if _CODE_RX is None:
            _CODE_RX = _re.compile(
                r"verification code|enter (?:the|your) (?:\d-digit |six-digit )?code|(?:we|target) (?:sent|texted|emailed)[^.]{0,40}code|"
                r"security code|one-time (?:pass)?code|confirm (?:it'?s|it is) you|verify (?:it'?s|it is) you|"
                r"enter the code", _re.I)
            _PX_RX = _re.compile(r"press\s*(?:&|and)\s*hold|human verification|verify you are (?:a )?human|"
                                 r"confirm you are (?:a )?human", _re.I)
        if not isinstance(info, dict):
            return "stall"
        blob = " ".join(str(info.get(k) or "") for k in ("text", "alerts", "headings", "title"))
        if info.get("px") or _PX_RX.search(blob):
            return "px_wall"
        if info.get("otp") or _CODE_RX.search(blob):
            return "needs_code"
    except Exception:
        pass
    return "stall"


def _classify_on() -> bool:
    return os.environ.get("TARGET_LOGIN_CLASSIFY", "0").strip() == "1"


def _max_attempts() -> int:
    """RELOGIN_MAX_ATTEMPTS: typed attempts per account per run (default 3, the proven count)."""
    try:
        return max(1, min(3, int(str(os.environ.get("RELOGIN_MAX_ATTEMPTS", "3")).strip() or "3")))
    except Exception:
        return 3


_EMAIL_RX = None


def _scrub(v):
    """Mask anything email-shaped (via _mask) in a str / list of str for the stall log. Never raises."""
    global _EMAIL_RX
    try:
        import re as _re
        if _EMAIL_RX is None:
            _EMAIL_RX = _re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
        if isinstance(v, (list, tuple)):
            return [_scrub(x) for x in v]
        if v is None or isinstance(v, (bool, int, float)):
            return v
        return _EMAIL_RX.sub(lambda m: _mask(m.group(0)), str(v))
    except Exception:
        return "?"


def _url_origin_path(u) -> str:
    """scheme://host/path only: never the query string or fragment (FX-1018's rule). Never raises."""
    try:
        from urllib.parse import urlsplit
        s = urlsplit(str(u or ""))
        return f"{s.scheme}://{s.netloc}{s.path}"[:200] if s.netloc else (s.path[:200] or "?")
    except Exception:
        return "?"


async def _stall_probe(tab, label) -> None:
    """2026-11-19: what is Target showing when a step does not advance? Until now a stall
    logged only 'did NOT advance' (business failed 3/3 on 11-06 with no recorded page).
    Read-only: URL, title, alert/error copy, a short text excerpt, PX markers, and one
    screenshot under logs/screenshots/login_stall_*.png. Never raises."""
    try:
        import datetime as _dt, os as _os, re as _re
        # D8: bounded (a hung CDP evaluate must not park the login) and every logged string is scrubbed
        info = await asyncio.wait_for(tab.evaluate(r"""(() => {
          const q = (s) => Array.from(document.querySelectorAll(s)).map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
          const txt = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim();
          return {
            url: String(location.href || ''), title: String(document.title || ''),
            alerts: q('[role="alert"], [aria-live], [data-test*="error" i], [class*="error" i], [id*="error" i]').slice(0, 6),
            headings: q('h1, h2').slice(0, 6),
            inputs: Array.from(document.querySelectorAll('input')).map(i => (i.type || '') + ':' + (i.name || i.id || '')).slice(0, 10),
            buttons: q('button').slice(0, 8),
            px: !!document.querySelector('#px-captcha, [id^="px-captcha"], [class*="px-captcha"]'),
            otp: !!document.querySelector('input[autocomplete="one-time-code"], input[name*="otp" i], input[id*="otp" i], input[name*="verification" i]'),
            pxEl: document.querySelectorAll('[id*="px-captcha" i], [class*="px-captcha" i]').length,
            pxFrame: Array.from(document.querySelectorAll('iframe')).filter(f => /px-captcha/i.test((f.id || '') + ' ' + (f.className || ''))).length,
            frames: document.querySelectorAll('iframe').length,
            ready: String(document.readyState || ''), bodyLen: txt.length,
            cookieNames: (() => { try { return document.cookie.split(';').map(c => c.trim()).filter(c => c.indexOf('=') > 0).map(c => c.split('=')[0].trim()).filter(n => /login|session|token|px|_px/i.test(n)).slice(0, 20); } catch (e) { return ['?']; } })(),
            cookieNameless: (() => { try { return document.cookie.split(';').map(c => c.trim()).filter(c => c && c.indexOf('=') <= 0).length; } catch (e) { return -1; } })(),
            text: txt.slice(0, 700)
          };
        })()"""), timeout=5)
        if isinstance(info, dict):
            global _LAST_FAIL_KIND
            _LAST_FAIL_KIND = _classify_info(info)
            if label == "signout-incomplete":
                # information only: a FAILKIND line is a verdict of a real login step (the gate parses them)
                log("STALL", f"signout-incomplete kind={_LAST_FAIL_KIND}")
            elif _classify_on():
                log("LOGIN", f"FAILKIND {label}={_LAST_FAIL_KIND}")
            log("STALL", f"{label}: url={_url_origin_path(info.get('url'))!r} title={_scrub(info.get('title'))!r} px={info.get('px')}")
            log("STALL", f"{label}: alerts={_scrub(info.get('alerts'))} headings={_scrub(info.get('headings'))}")
            log("STALL", f"{label}: inputs={_scrub(info.get('inputs'))} buttons={_scrub(info.get('buttons'))}")
            log("STALL", f"{label}: ready={info.get('ready')} bodyLen={info.get('bodyLen')} frames={info.get('frames')} "
                         f"px_elements={info.get('pxEl')} px_iframes={info.get('pxFrame')} "
                         f"cookie_names(non-HttpOnly, filtered)={_scrub(info.get('cookieNames'))} "
                         f"cookie_nameless={info.get('cookieNameless')}")
            log("STALL", f"{label}: text={_scrub(info.get('text'))!r}")
        try:
            _os.makedirs('logs/screenshots', exist_ok=True)
            safe = _re.sub(r'[^A-Za-z0-9_-]', '_', str(label))[:40]
            path = f"logs/screenshots/login_stall_{safe}_{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            await asyncio.wait_for(tab.save_screenshot(path), timeout=10)
            log("STALL", f"{label}: screenshot -> {path}")
        except Exception as e:
            log("STALL", f"{label}: screenshot failed ({type(e).__name__}: {e})")
    except Exception as e:
        log("STALL", f"{label}: probe failed ({type(e).__name__}: {e})")


async def _kmsi_state(tab) -> str:
    # 'checked' | 'unchecked' | 'absent' — pure querySelector (no element passing).
    try:
        return await tab.evaluate(
            "(()=>{const e=document.querySelector('#keepMeSignedIn');"
            "return e?(e.checked?'checked':'unchecked'):'absent';})()")
    except Exception:
        return 'absent'


async def ensure_kmsi(tab):
    state = await _kmsi_state(tab)
    if state == 'absent':
        log("KMSI", "checkbox not on this screen"); return
    if state == 'checked':
        log("KMSI", "already checked"); return
    # 1) native label click (the styled label toggles the hidden input)
    try:
        lbl = await tab.select('label[for="keepMeSignedIn"]', timeout=1)
        if lbl:
            await lbl.click()
    except Exception:
        pass
    if await _kmsi_state(tab) != 'checked':
        # 2) native checkbox click
        try:
            cb = await tab.select('#keepMeSignedIn', timeout=1)
            if cb:
                await cb.click()
        except Exception:
            pass
    if await _kmsi_state(tab) != 'checked':
        # 3) JS click + forced state + change (React)
        try:
            await tab.evaluate("""(()=>{const e=document.querySelector('#keepMeSignedIn');
              if(e){e.click(); if(!e.checked){e.checked=true;
              e.dispatchEvent(new Event('click',{bubbles:true}));
              e.dispatchEvent(new Event('change',{bubbles:true}));}}})()""")
        except Exception:
            pass
    log("KMSI", "enabled" if await _kmsi_state(tab) == 'checked' else "could NOT enable")


async def reveal_password(tab) -> bool:
    async def pw():
        return bool(await _find_input(tab, ('input[type="password"]',), timeout=2))
    if await pw():
        return True
    for method in ('native', 'js', 'dispatch'):
        try:
            if method == 'native':
                opt = await tab.select('#password', timeout=3)
                if opt and not await tab.evaluate("el => el.tagName === 'INPUT'", opt):
                    await opt.click()
            elif method == 'js':
                await tab.evaluate("(()=>{const e=document.querySelector('#password');if(e&&e.tagName!=='INPUT'){e.click();}})()")
            else:
                await tab.evaluate("""(()=>{const e=document.querySelector('#password');
                  if(!e||e.tagName==='INPUT')return;const r=e.getBoundingClientRect();
                  const o={bubbles:true,cancelable:true,composed:true,clientX:r.x+r.width/2,clientY:r.y+r.height/2};
                  for(const t of ['pointerdown','mousedown','pointerup','mouseup','click'])e.dispatchEvent(new MouseEvent(t,o));})()""")
        except Exception:
            pass
        await asyncio.sleep(2.5)
        if await pw():
            log("LOGIN", f"password field revealed via {method}")
            return True
    return False


# FX-1214-ENTRY (RELOGIN_SIGNIN_RECOVER=1, default OFF = the pre-12-14 sequence exactly).
# CAUSE of "username field NOT found" [MEASURED 2026-12-14 in lab runs on a cookie-less alt-1 profile, nothing typed;
# the lab logs are not in relogin.log]: Target's sign-in page only renders when the browser holds a `login-session`
# cookie, and that cookie is created by gsp.target.com/gsp/authentications/v1/auth_codes, which /account (or the
# homepage's "Sign in or create account" button) navigates through before it lands on /login. A browser WITHOUT it
# that opens the sign-in URL directly gets /login 200 and is then sent to the homepage with the sign-in flyout open.
# login() opens that URL directly, so it only worked when full_signout's verify had already gone
# /account -> auth_codes -> /login ("SIGNED OUT": 0 of 159 scripted logins missed the field); after "STILL HAS
# SESSION" (21 of 27 missed it) the hand-off had not finished inside the 3 s wait, or the hard clear wiped the cookie.
# Recovery, all untyped and time-bounded (~100 s worst case): get the cookie through /account, else through the
# flyout button, then REOPEN the normal sign-in URL so the page is the usual variant (a flyout-entered page has no
# keep-me-signed-in checkbox); only if that reopen bounces again is the rung's own page used.
# Also read by the in-bot credential relogin (session_manager calls login()), dormant while TARGET_RELOGIN_MAX_PER_6H=0.
_USER_CSS_FIRST = 'input[name="username"], input#username'
_USER_CSS_REST = 'input[type="email"], input[autocomplete="username"], input[name="email"]'
_SIGNIN_URL = ("https://www.target.com/login?client_id=ecom-web-1.0.0"
               "&ui_namespace=ui-default&actions=create_session_request_username")


def _signin_recover_on() -> bool:
    return os.environ.get("RELOGIN_SIGNIN_RECOVER", "0").strip() == "1"


async def _poll_username(tab, secs: float):
    """The username input within ~secs of wall clock (each look is itself bounded), else None. Same selectors as
    the old search, same preference: name=username / #username before the generic ones."""
    end = time.monotonic() + max(1.0, float(secs))
    while True:
        for css in (_USER_CSS_FIRST, _USER_CSS_REST):
            try:
                el = await asyncio.wait_for(_find_input(tab, (css,), timeout=1), timeout=4)
            except Exception:
                el = None
            if el:
                return el
        if time.monotonic() >= end:
            return None
        await asyncio.sleep(0.5)


async def _recover_signin_entry(tab):
    """The username input, or None. Types nothing. Every step is bounded and wrapped."""
    async def _ev(js, default):
        try:
            return await asyncio.wait_for(tab.evaluate(js), timeout=5)
        except Exception:
            return default

    async def _at():
        return _url_origin_path(await _ev("String(location.href||'')", "?"))

    async def _rung(name):
        if name == "account":
            await asyncio.wait_for(tab.get("https://www.target.com/account"), timeout=20)
            return await _poll_username(tab, 12)
        if not await asyncio.wait_for(_click_button_by_text(tab, "sign in or create account"), timeout=8):
            log("LOGIN", "recover flyout: no 'Sign in or create account' button on this page")
            return None
        return await _poll_username(tab, 10)

    log("LOGIN", f"sign-in URL did not show the username field (at={await _at()}) -- recovering the sign-in entry")
    if await _ev("!!document.querySelector('#px-captcha,[id^=\"px-captcha\"],[class*=\"px-captcha\"]')", False):
        log("LOGIN", "recover: a PX challenge is on the page -- not touching it")
        return None
    for rung in ("account", "flyout"):
        try:
            el = await _rung(rung)
            log("LOGIN", f"recover {rung}: username field {'FOUND' if el else 'still missing'} (at={await _at()})")
            if not el:
                continue
            # the login-session cookie exists now: reopen the normal URL so the page is the usual variant
            await asyncio.wait_for(tab.get(_SIGNIN_URL), timeout=20)
            el = await _poll_username(tab, 8)
            log("LOGIN", f"recover {rung}: normal sign-in URL reopened, username field "
                         f"{'FOUND' if el else 'still missing'} (at={await _at()})")
            if el:
                return el
            el = await _rung(rung)       # the reopen bounced again: use the rung's own page
            if el:
                log("LOGIN", f"recover {rung}: using the page the {rung} step opened")
                return el
        except Exception as e:
            log("LOGIN", f"recover {rung}: {type(e).__name__} -- next step")
    return None


async def login(tab, email, password) -> bool:
    global _LAST_FAIL_KIND, _USERNAME_TYPED, _PW_SUBMITTED
    _LAST_FAIL_KIND = ""
    log("LOGIN", "navigating to username-request sign-in...")
    await tab.get("https://www.target.com/login?client_id=ecom-web-1.0.0"
                  "&ui_namespace=ui-default&actions=create_session_request_username")
    await asyncio.sleep(3.5)

    if _signin_recover_on():
        # FX-1214-ENTRY: a wall-clock 8 s search over the same selectors, then the untyped ladder
        ef = await _poll_username(tab, 8) or await _recover_signin_entry(tab)
    else:
        ef = await _find_input(tab, ('input[name="username"]', 'input#username', 'input[type="email"]',
                                     'input[autocomplete="username"]', 'input[name="email"]'), timeout=6)
    if not ef:
        log("LOGIN", "username field NOT found")
        await _stall_probe(tab, "username-missing")     # 12-13: what page was it? (nothing typed yet)
        return False
    await ef.click(); await asyncio.sleep(0.3)
    await _type_humanish(ef, email)
    _USERNAME_TYPED += 1
    await asyncio.sleep(0.3)
    if not await _fill_verified(tab, 'input[name="username"], input[type="email"], input#username', email):
        log("LOGIN", "username did not register reliably — re-filled via React setter")
    else:
        log("LOGIN", "username typed + verified")

    # Continue off the username screen (reuses the robust _advance: requestSubmit
    # first, then click/Enter/JS, waiting for the button to enable and for the
    # screen to change). Advance = username input no longer present.
    async def _username_present():
        return bool(await _find_input(tab, ('input[name="username"]', 'input[type="email"]', 'input#username'), timeout=1))
    if not await _advance(tab, _username_present, "username"):
        log("LOGIN", "could NOT advance past username"); return False

    if not await reveal_password(tab):
        log("LOGIN", "could NOT reach password field after username")
        await _stall_probe(tab, "password-missing")
        return False

    await ensure_kmsi(tab)
    pw = await _find_input(tab, ('input[type="password"]',), timeout=4)
    if not pw:
        log("LOGIN", "password field vanished")
        await _stall_probe(tab, "password-vanished")
        return False
    await pw.click(); await asyncio.sleep(0.3)
    await _type_humanish(pw, password)
    await asyncio.sleep(0.3)
    if await _fill_verified(tab, 'input[type="password"]', password):
        log("LOGIN", "password typed + verified")
    else:
        log("LOGIN", "password re-filled via React setter")

    async def _password_present():
        return bool(await _find_input(tab, ('input[type="password"]',), timeout=1))
    _PW_SUBMITTED += 1      # the password is about to be submitted: THIS is a typed login attempt
    await _advance(tab, _password_present, "password")
    await asyncio.sleep(4)
    if _classify_on():
        # FX-1210-ALLMEMBER: read the page BEFORE the /account navigation wipes a code prompt.
        # Read-only; only a code / PX page is recorded (and only used when the login then fails).
        try:
            _post = await tab.evaluate(
                "(()=>({text:((document.body&&document.body.innerText)||'').replace(/\\s+/g,' ').slice(0,700),"
                "title:String(document.title||''),"
                "px:!!document.querySelector('#px-captcha,[id^=\"px-captcha\"],[class*=\"px-captcha\"]'),"
                "otp:!!document.querySelector('input[autocomplete=\"one-time-code\"],input[name*=\"otp\" i],input[id*=\"otp\" i]')}))()")
            _k = _classify_info(_post)
            if _k in ("needs_code", "px_wall"):
                _LAST_FAIL_KIND = _k
                log("LOGIN", f"FAILKIND post-password={_k}")
                await _stall_probe(tab, f"post-password-{_k}")   # state + one screenshot for the operator
        except Exception as _e:
            log("LOGIN", f"post-password classify skipped ({type(_e).__name__})")
    return await _on_account_page_loggedin(tab)


def _mask(email: str) -> str:
    if '@' in email:
        nm, dom = email.split('@', 1)
        return nm[:3] + '***@' + dom
    return (email[:3] + '***') if email else '(none)'


def _note_dead(acc_id: str) -> None:
    """FX-1210-ALLMEMBER: the refresh-only pass found this account's LIVE /account check failed. Record it
    (state/all_member_dead.json {acct: epoch}; `all_members.py --phase dead` reads and clears it) and print a
    machine-readable line. Never raises."""
    try:
        import json
        path = ROOT / "state" / "all_member_dead.json"
        d = {}
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            d = d if isinstance(d, dict) else {}
        except Exception:
            d = {}
        d[str(acc_id)] = time.time()
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, path)
        log("ALLMEMBER_DEAD", f"{acc_id}: live /account check failed in the refresh-only pass")
    except Exception as e:
        print(f"[ALLMEMBER_DEAD] {acc_id}: could not record ({e})", flush=True)


async def relogin_account(acc: dict, force: bool = False, manual: bool = False) -> bool:
    """Ensure ONE account is logged in + saved. Validate-first: if already logged
    in, just refresh cookies; else own profile+identity -> sign out -> re-login
    with this account's email+password -> save. force=True always re-logs in.
    manual=True: open the login (through this account's IP) and PAUSE for you to
    sign in by hand — for one-time enrollment on a new IP that triggers a device
    challenge the automated flow can't clear.
    Each account is fully isolated (own profile dir + own session file)."""
    acc_id = acc["account_id"]
    creds_ok = bool(acc["username"] and acc["password"] and acc["password"] != "REPLACE_ME")
    log("ACCOUNT", f"=== {acc_id} | {_mask(acc['username'])} | profile={acc['profile_dir']} "
                   f"| session={acc['session_path']} | creds={'OK' if creds_ok else 'MISSING'} ===")
    if not creds_ok:
        log("ACCOUNT", f"{acc_id}: skipped — no valid email+password in config")
        return False

    import zendriver as uc
    identity = build_identity(acc_id, timezone=acc["timezone"] or None)
    # fingerprint-chromium (flag-gated): log in on the SAME engine-level device the
    # purchase browser spends this session on — else the cookie is minted on the
    # system-Chrome device H and spent on the fp device P, the exact cross-device
    # signal fp-chromium removes (2026-08-11 review). No-op when TARGET_FP_CHROMIUM off.
    try:
        from src.session.fp_chromium import login_overrides as _fp_ov, login_profile_dir as _fp_pd
        _fp_exec, _fp_args = _fp_ov(acc_id, acc.get("timezone") or None)
        # Pass acc_id so TARGET_FP_CHROMIUM_SKIP keeps this account's login on its
        # REAL profile (matches login_overrides, which already gets the id) — else
        # a skipped account with login-fp on would land in the 148 -fp profile.
        _prof_name = _fp_pd(acc["profile_dir"], acc_id)
    except Exception as _fp_e:
        _fp_exec, _fp_args, _prof_name = None, [], acc["profile_dir"]
        log("FP", f"{acc_id}: fp-chromium lookup skipped ({_fp_e})")
    profile_dir = ROOT / _prof_name; profile_dir.mkdir(parents=True, exist_ok=True)
    browser_args = ["--window-size=1920,1080"]
    if _fp_exec:
        browser_args += _fp_args
        log("FP", f"{acc_id}: fingerprint-chromium ACTIVE exec={_fp_exec} profile={profile_dir.name} args={_fp_args}")

    # Per-account exit IP: if proxy_url is set, LOGIN exits the SAME IP the purchase
    # path uses (coherence — cookies minted on the IP they're used from). BD auth
    # URLs go through a local forwarder (Chrome can't do inline auth); plain
    # host:port pass through; empty = home IP. Forwarder port 25000+ (distinct from
    # harvest 24000 / purchase 23000 / stock 22000); accounts run sequentially so
    # one port is reused safely.
    fwd_pool = None
    proxy_url = (acc.get("proxy_url") or "").strip()
    # RELOGIN_SKIP_PROXY=1 enrolls on the HOME IP without editing the config (the
    # purchase path keeps its per-account BD IP). Diagnostic/fallback for the case
    # where the BD IP is what Target's login-surface Shape is rejecting.
    if os.environ.get("RELOGIN_SKIP_PROXY", "").lower() in ("1", "true", "yes"):
        if proxy_url:
            log("PROXY", f"{acc_id}: proxy SKIPPED (RELOGIN_SKIP_PROXY=1) — login via HOME IP")
        proxy_url = ""
    if proxy_url:
        low = proxy_url.lower()
        if "@" in proxy_url or "brd." in low or "superproxy" in low:
            try:
                from src.proxy.local_forwarder import ForwarderPool
                fwd_pool = ForwarderPool()
                fwd_pool.add_upstream(proxy_url, 25000)
                await fwd_pool.start_all()
                browser_args.append("--proxy-server=127.0.0.1:25000")
                log("PROXY", f"{acc_id}: login+purchase exit via account BD IP (forwarder 25000)")
            except Exception as e:
                log("PROXY", f"{acc_id}: forwarder failed ({e}) — falling back to HOME IP")
                fwd_pool = None
        else:
            browser_args.append(f"--proxy-server={proxy_url}")
            log("PROXY", f"{acc_id}: login+purchase exit via {proxy_url}")

    _cfg = uc.Config(
        user_data_dir=str(profile_dir.resolve()), headless=False, browser_args=browser_args,
        sandbox=platform.system() != "Darwin",
        browser_connection_timeout=1.0, browser_connection_max_tries=30)
    if _fp_exec:
        _cfg.browser_executable_path = _fp_exec
    browser = await uc.start(_cfg)
    try:
        tab = browser.tabs[0] if browser.tabs else await browser.get("about:blank")
        await _suppress_passkey_dialog(tab, acc_id)     # FX-1214-PASSKEY: before any navigation; no-op with the flag off
        # Fingerprint spoofing can BACKFIRE on Target's Shape-protected login when the
        # spoofed Chrome build drifts from the real installed Chrome (stale _CHROME_BUILDS
        # vs a much newer Chrome = an incoherent UA/JA3 that Shape flags -> generic
        # "Something went wrong" block). RELOGIN_SKIP_FINGERPRINT=1 logs in with the real
        # browser identity (diagnostic + fallback for the new-account enrollment case).
        if _fp_exec:
            log("INIT", f"{acc_id}: JS identity SKIPPED — fingerprint-chromium engine-level device active")
        elif os.environ.get("RELOGIN_SKIP_FINGERPRINT", "").lower() in ("1", "true", "yes"):
            log("INIT", f"{acc_id}: fingerprint SKIPPED (RELOGIN_SKIP_FINGERPRINT=1) — using real browser identity")
        else:
            await apply_identity(tab, identity)
            log("INIT", f"{acc_id}: identity applied (tz={identity['timezone']})")

        # MANUAL enrollment: open the login (through this account's IP) and let the
        # operator sign in + clear any one-time device challenge by hand, then save.
        if manual:
            # 2026-09-04: --force in manual mode signs out FIRST so the hand-login
            # prompt actually appears. Without it a dead-but-present session (login
            # cookie there, but it can only mint a GUEST token — alt-1 tonight)
            # passes the "already logged in" check below and gets re-saved as
            # guest forever; every 23:45/00:01 attempt skipped for that reason.
            if force:
                log("MANUAL", f"{acc_id}: --force -> full sign-out first so you get a real login prompt")
                await full_signout(tab)
            await tab.get("https://www.target.com/account")
            await asyncio.sleep(3)
            _was_in = await _on_account_page_loggedin(tab)
            if _was_in:
                log("MANUAL", f"{acc_id}: already logged in")
            else:
                print(f"\n  >>> [{acc_id}] LOG IN BY HAND in the browser window "
                      f"(email {_mask(acc['username'])}), clear any one-time code AND any "
                      f"'Press & Hold' human-verification widget (HUMAN Security, 2026-09), "
                      f"wait until the /account page shows your name, then press ENTER here <<<", flush=True)
                await asyncio.get_event_loop().run_in_executor(None, input, "")
            ok = await _on_account_page_loggedin(tab)
            log("RESULT", f"{acc_id}: {'LOGGED IN ✅' if ok else 'NOT logged in ❌'}")
            if ok:
                cookies = await _export_cookies(tab)
                _write_session(ROOT / acc["session_path"], cookies, identity)
                auth = [h for h in AUTH_COOKIE_HINTS if any(h in c["name"] for c in cookies)]
                log("SAVE", f"{acc_id}: saved {acc['session_path']} ({len(cookies)} cookies, auth={auth})")
                if force or not _was_in:
                    _clear_boot_skip(acc_id)
            return ok

        # VALIDATE-FIRST: if the saved session is still logged in, just refresh its
        # cookies and skip the full sign-out+login. Minimizes real logins (each one
        # is Shape exposure + a new-device-challenge risk); only dead accounts get a
        # full re-login. Pass force=True to always re-login from scratch.
        if not force and await _on_account_page_loggedin(tab):
            cookies = await _export_cookies(tab)
            _write_session(ROOT / acc["session_path"], cookies, identity)
            auth = [h for h in AUTH_COOKIE_HINTS if any(h in c["name"] for c in cookies)]
            # FX-1014-JARGUARD: the /account test above passes guests (C-1014-02) — name them.
            _guest = ""
            try:
                from src.jar_guard import enabled as _jg_on, sut_of as _jg_sut
                if _jg_on() and _jg_sut(cookies) == "G":
                    _guest = " ⚠ GUEST (sut=G) — the profile is signed out"
            except Exception:
                pass
            log("RESULT", f"{acc_id}: already logged in ✅ (cookies refreshed, {len(cookies)} cookies, auth={auth}){_guest}")
            return True

        if os.environ.get("RELOGIN_NO_TYPED_LOGIN", "0") == "1" and not force:
            # FX-1210-ALLMEMBER: with the gate armed, tools/ops/all_members.py owns every typed login
            # (hand-login env, capped per 6 h); this validate-first pass only refreshes living sessions.
            log("RESULT", f"{acc_id}: NOT logged in ❌ (typed login skipped: the ALLMEMBER gate owns repairs)")
            _note_dead(acc_id)
            return False

        # Retry the whole sign-out + login up to 3× — attempts are independent and
        # CDP form-submit on Target's React login is intermittently a no-op, so a
        # couple of retries take per-attempt reliability to near-certain.
        ok = False
        global _USERNAME_TYPED, _PW_SUBMITTED, _LAST_FAIL_KIND
        _USERNAME_TYPED = 0
        _PW_SUBMITTED = 0
        _n_max = _max_attempts()
        for attempt in range(1, _n_max + 1):
            log("ACCOUNT", f"{acc_id}: attempt {attempt}/3")
            await full_signout(tab)
            if _SIGNOUT_INCOMPLETE:
                # FX-1213-SIGNOUT: still sessioned after the hard clear. Record the page (read-only), then
                # go on to the normal sign-in navigation + username search: a 3/7 case on /account worked.
                _LAST_FAIL_KIND = ""
                await _stall_probe(tab, "signout-incomplete")
                if _classify_on() and _LAST_FAIL_KIND == "px_wall":
                    # H3: a PX-flagged session: typing the email + password into it only deepens the wall
                    _FAIL_KIND[acc_id] = "px_wall"
                    log("ACCOUNT", f"{acc_id}: px_wall at signout-incomplete -- NOT typing a login, NOT retrying")
                    ok = False
                    break
            ok = await login(tab, acc["username"], acc["password"])
            if ok:
                break
            if _classify_on() and _LAST_FAIL_KIND in ("needs_code", "px_wall"):
                # FX-1210-ALLMEMBER: a code prompt cannot be typed past and a PX wall deepens on retry.
                _FAIL_KIND[acc_id] = _LAST_FAIL_KIND
                log("ACCOUNT", f"{acc_id}: {_LAST_FAIL_KIND} -- NOT retrying")
                break
            if attempt >= _n_max:
                break
            log("ACCOUNT", f"{acc_id}: attempt {attempt} did not log in — retrying")
            await asyncio.sleep(2)
        log("RESULT", f"{acc_id}: {'LOGGED IN ✅' if ok else 'NOT logged in ❌ (after 3 attempts)'}")
        if not ok and (attempt != 3 or acc_id in _FAIL_KIND or _PW_SUBMITTED != attempt):
            # typed = attempts where the PASSWORD was submitted (12-13: a page that never offered the username
            # field used to log attempts=1 with nothing typed); username_typed = attempts that typed the email
            log("RESULT", f"{acc_id}: FX-1210 actual typed attempts={_PW_SUBMITTED} username_typed={_USERNAME_TYPED} "
                          f"kind={_FAIL_KIND.get(acc_id, 'stall')}")
        if ok:
            cookies = await _export_cookies(tab)
            _write_session(ROOT / acc["session_path"], cookies, identity)
            auth = [h for h in AUTH_COOKIE_HINTS if any(h in c["name"] for c in cookies)]
            log("SAVE", f"{acc_id}: saved {acc['session_path']} ({len(cookies)} cookies, auth={auth})")
            _clear_boot_skip(acc_id)
        return ok
    finally:
        await asyncio.sleep(1)
        try:
            await browser.stop()
        except Exception:
            pass
        if fwd_pool is not None:
            try:
                await fwd_pool.stop_all()
            except Exception:
                pass


def _bot_is_running() -> bool:
    """True when a live app.py process is detected on this box.

    Used by the live-bot guard below. Deliberately fails OPEN: any detection
    error (no PowerShell, odd locale, permissions) returns False so a genuine
    recovery relogin is never blocked by the guard itself.
    """
    try:
        import subprocess
        # Emit ONE line per process ("<pid>\t<command line>") with any embedded
        # newlines flattened. A raw CommandLine dump splits multi-line commands
        # across output lines, which would evaluate the exclusions below against
        # the wrong fragment (a `python -c` script merely containing the text
        # "app.py" then reads as a live bot).
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name like '%python%'\" | "
             "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine -replace "
             "'[\\r\\n]+',' ')\" }"],
            capture_output=True, text=True, timeout=15).stdout or ""
    except Exception:
        return False
    me = str(os.getpid())
    for line in out.splitlines():
        pid, _, cmd = line.partition("\t")
        if not cmd or pid.strip() == me:
            continue
        low = cmd.lower()
        # Substring match also catches test_app.py / unified_app.py — those drive
        # the same Chrome profiles, so a relogin is equally destructive there.
        if "app.py" in low and "relogin_one" not in low:
            return True
    return False


async def main():
    args = sys.argv[1:]
    if not args:
        print("usage: python relogin_one.py <account_id|all> [more ids...] [--dry]")
        return 2
    dry = "--dry" in args
    force = "--force" in args
    manual = "--manual" in args
    ids = [a for a in args if not a.startswith("--")]
    accounts = load_accounts(DEFAULT_CONFIG)
    by_id = {a["account_id"]: a for a in accounts}

    if "all" in ids:
        selected = accounts
    else:
        selected = [by_id[i] for i in ids if i in by_id]
        missing = [i for i in ids if i not in by_id]
        for m in missing:
            log("PLAN", f"no enabled account '{m}' in config")
    if not selected:
        print("no matching enabled accounts"); return 2

    log("PLAN", f"{len(selected)} account(s): " +
                ", ".join(f"{a['account_id']}({_mask(a['username'])})" for a in selected))
    if dry:
        log("PLAN", "dry run — no browser launched."); return 0

    # ── Live-bot guard (2026-08-04) ──────────────────────────────────────────
    # 20:24 on 08-04 a relogin ran against the STILL-RUNNING bot: the signout
    # cleared cookies+storage on a profile Chrome held locked, the login then
    # died at "username field NOT found", and primary's target.json was left
    # rewritten at 24KB (vs 56-57KB for the untouched accounts) — a destroyed
    # session going into the next drop window. A relogin can never safely share
    # a profile with a live app.py, so refuse instead of corrupting it.
    # Fails OPEN (any detection error => proceed) so this can't block a real
    # recovery. Override: --allow-while-running.
    if "--allow-while-running" not in args and _bot_is_running():
        log("PLAN", "REFUSING: app.py is already running — a relogin would clear "
                    "cookies on a profile the live bot holds locked and can leave "
                    "the saved session destroyed (08-04 incident). Stop the bot "
                    "first, or re-run with --allow-while-running if you are sure.")
        return 2

    results = {}
    for idx, acc in enumerate(selected):
        if idx:
            import random
            delay = random.uniform(4.0, 8.0)
            log("PLAN", f"...staggering {delay:.1f}s before next account...")
            await asyncio.sleep(delay)
        try:
            results[acc["account_id"]] = await relogin_account(acc, force=force, manual=manual)
        except Exception as e:
            log("RESULT", f"{acc['account_id']}: ERROR {type(e).__name__}: {e}")
            results[acc["account_id"]] = False

    print("\n===== SUMMARY =====")
    for aid, ok in results.items():
        print(f"  {aid:12s}: {'✅ logged in + saved' if ok else '❌ FAILED'}")
    n_ok = sum(1 for v in results.values() if v)
    print(f"  {n_ok}/{len(results)} accounts logged in.")
    if "all" not in ids and len(results) == 1 and n_ok == 0 and _FAIL_KIND:
        # FX-1210-ALLMEMBER: distinct codes for an EXPLICIT single-account call (the wrapper gate), never
        # for `relogin_one.py all` that happens to have one enabled account (the wrapper ignores its rc).
        return {"needs_code": 4, "px_wall": 5}.get(next(iter(_FAIL_KIND.values())), 1)
    return 0 if n_ok == len(results) else 1


def _arm_deadman():
    """Global deadman: hard-exit if the whole run overstays its welcome.

    The nightly wrapper runs this script SYNCHRONOUSLY before launching (and
    when relaunching) app.py. Several navigations in the login flow are
    unbounded CDP awaits — a dead websocket or a hung Shape challenge would
    park this process forever, and the bot would never come up that night
    (2026-07-05 readiness audit). Exit code 86 marks the timeout so the wrapper
    log shows what happened.

    Logins run SEQUENTIALLY (with a 4-8s stagger), so the budget must SCALE with
    enabled-account count — a fixed 600s ceiling sized for 3 accounts would
    force-exit a larger fleet before app.py comes up (2026-08-11 pre-scale
    review). budget = max(600, BASE + PER*N). An explicit RELOGIN_DEADMAN_S
    overrides the scaling entirely (0 disables); BASE/PER are tunable via
    RELOGIN_DEADMAN_BASE_S / RELOGIN_DEADMAN_PER_ACCT_S.
    """
    explicit = os.environ.get("RELOGIN_DEADMAN_S")
    if explicit is not None:
        try:
            budget = float(explicit)
        except ValueError:
            budget = 600.0
        why = f"explicit RELOGIN_DEADMAN_S={explicit}"
    else:
        try:
            n = len(load_accounts(DEFAULT_CONFIG))
        except Exception:
            n = 3
        base = float(os.environ.get("RELOGIN_DEADMAN_BASE_S", "120"))
        per = float(os.environ.get("RELOGIN_DEADMAN_PER_ACCT_S", "90"))
        budget = max(600.0, base + per * n)
        why = f"scaled max(600, {base:.0f}+{per:.0f}*{n})"
    try:
        log("PLAN", f"[DEADMAN] armed {budget:.0f}s ({why})")
    except Exception:
        pass
    if budget <= 0:
        return
    import threading

    def _bang():
        try:
            sys.stderr.write(f"\n[DEADMAN] relogin_one.py exceeded {budget:.0f}s — force-exiting (code 86)\n")
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(86)

    t = threading.Timer(budget, _bang)
    t.daemon = True
    t.start()


def _sigint_attrib_line(signum=None):
    """2026-10-19 TARGET_SIGINT_ATTRIB: one attribution line for a console Ctrl+C (same format as
    app.py's helper). Reports last-input idle ms, the foreground window title and whether
    tools/ops/bot_ctl.py stamped a stop in the last 30 s. Never raises, never sleeps."""
    idle = fg = age = None
    try:
        import ctypes

        class _LII(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        lii = _LII()
        lii.cbSize = ctypes.sizeof(_LII)
        u32 = ctypes.WinDLL("user32")
        k32 = ctypes.WinDLL("kernel32")
        if u32.GetLastInputInfo(ctypes.byref(lii)):
            idle = int((k32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF)
    except Exception:
        pass
    try:
        import ctypes
        u32 = ctypes.WinDLL("user32")
        u32.GetForegroundWindow.restype = ctypes.c_void_p
        u32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        hwnd = u32.GetForegroundWindow()
        fg = ""
        if hwnd:
            buf = ctypes.create_unicode_buffer(256)
            u32.GetWindowTextW(hwnd, buf, 256)
            fg = buf.value[:80]
    except Exception:
        fg = None
    try:
        import json
        with open(ROOT / "state" / "last_bot_ctl_stop.json", "r", encoding="utf-8") as f:
            age = time.time() - float(json.load(f)["ts"])
    except Exception:
        age = None
    spid = ppid = None
    anc = False
    try:
        import json
        with open(ROOT / "state" / "last_bot_ctl_stop.json", "r", encoding="utf-8") as f:
            spid = int(json.load(f)["pid"])
    except Exception:
        spid = None
    try:
        ppid = os.getppid()
    except Exception:
        ppid = None
    try:
        # a fresh stamp only counts when the stamped pid (the wrapper bot_ctl signalled) is OUR ancestor
        import psutil
        # probe only when the stamp is fresh (a stale stamp file is never deleted; psutil costs ~50 ms)
        anc = bool(spid is not None and age is not None and -5.0 <= age < 30.0
                   and spid in [p.pid for p in psutil.Process().parents()[:5]])
    except Exception:
        anc = False
    try:
        fg_txt = "?" if fg is None else "".join(
            c if (c.isprintable() and c != '"') else "'" if c == '"' else " " for c in str(fg))[:80]
        who = "bot_ctl stop" if (age is not None and -5.0 <= age < 30.0 and anc) else "UNATTRIBUTED"
        return (f'[SYSTEM] [SIGINT_ATTRIB] signum={signum} '
                f'idle_ms={"?" if idle is None else idle} fg="{fg_txt}" '
                f'bot_ctl_stamp_age_s={"none" if age is None else int(age)} '
                f'stamp_pid={"none" if spid is None else spid} ppid={"?" if ppid is None else ppid} -> {who}')
    except Exception:
        return f"[SYSTEM] [SIGINT_ATTRIB] signum={signum} (line build failed)"


def _sigint_attrib_emit(signum=None):
    """Write the attribution line to stderr and logs/relogin.log. Never raises."""
    try:
        line = _sigint_attrib_line(signum)
        try:
            sys.stderr.write(line + "\n")
            sys.stderr.flush()
        except Exception:
            pass
        try:
            _LOGFILE.parent.mkdir(exist_ok=True)
            with open(_LOGFILE, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} {line}\n")
        except Exception:
            pass
    except Exception:
        pass


if __name__ == "__main__":
    _arm_deadman()
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        # 10-19 TARGET_SIGINT_ATTRIB: attribute an unexplained console Ctrl+C; exit path unchanged.
        if os.environ.get("TARGET_SIGINT_ATTRIB") == "1":
            _sigint_attrib_emit(2)
        raise
