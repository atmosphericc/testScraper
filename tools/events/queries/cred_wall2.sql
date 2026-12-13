-- cred_wall2: per run x credential source -- of the shots that PASSED the edge limiter,
-- how many reached the cart service vs died at the Shape keyless-401 (wall 2), split by cred_source.
-- The regime-vs-degradation discriminator (FX E1, landed 2026-11-06, post-run wf_1656c678-6c2).
--
-- WHY THIS EXISTS: on 2026-11-06 the limiter admitted 273 shots (a first for the zero-night era) but
-- ALL 273 were the page_signed fallback (the harvest bank was PX-walled empty 04:35-09:31), and
-- page_signed is denied at the SSX hop ~99% historically. Read naively, 273/273 keyless-401 looks like
-- Shape hardening; split by cred_source it is the page_signed base rate with ZERO admitted banked_replay
-- to compare against. This query makes that split explicit so the confound can never be laundered again.
--
-- wall-1 PASS = gate IN (wall2_denied, admitted_fs, cart, inventory, cart_limit)  [same taxonomy as walls.sql]
-- reached_cart = wall-1 pass MINUS wall2_denied = gate IN (admitted_fs, cart, inventory, cart_limit)
--
-- READOUT RULE (pre-registered; n = the banked_replay past_limiter count on the run):
--   REGIME-HARDENING  claimable ONLY if banked_replay past_limiter n>=20 AND its reached_pct falls below the
--                     historical home-line banked reach-cart band (~29-43%; home 65/151, 09-11..10-29).
--   CONFOUNDED        if >90% of the past-limiter shots are page_signed -> the bank was empty/walled, every
--                     admitted shot used the fallback Shape rejects ~99%; the 401 rate is the page_signed
--                     base rate, NOT measured Shape hardening. (run_20261106_001109 returns this: 273/273.)
--   INCONCLUSIVE      otherwise (too few admitted banked_replay shots to read a rate).
--
-- 2026-11-20 FX-1120-STALE (pre-registered): a third row, cred_source = banked_stale = a shot that carried a set
-- from the bank's STALE tier: a set that LEFT the fresh tier -- aged past the 300 s TTL/cap, or (rarely) evicted by
-- capacity while still inside it -- used because the fresh tier was empty, so without the tier this shot would have
-- been page_signed. NOTE a banked_stale shot is therefore not always >300 s old: read the age question from
-- `q.py cred_stale_age` (its a<300 bucket is the capacity-evicted case), and read THIS pooled row as "what the shots
-- that would have been page_signed did instead". The readout compares banked_stale against page_signed, the control
-- it replaces; a night where page_signed + banked_stale together exceed 90% of the admitted shots is still a
-- walled-empty FRESH bank (Wall A failed) even when the stale sets pass:
--   KEEP   banked_stale past_limiter >= 20 AND reached_pct clearly above page_signed's (~0.4%, 1/284 home lifetime)
--   KILL   reached_pct ~= page_signed's at n >= 20, OR any 403 / 431 / 503 / PX escalation on banked_stale shots
--   NO DATA  past_limiter < 20 (the edge did not admit enough stale-carrying shots to read).
-- Age curve: `q.py cred_stale_age` bins banked_stale by bank_age_s (300-600 / 600-900 / 900-1800 / 1800-3600 / >3600).
SELECT COALESCE(s.cred_source, '?') AS cred_source,
       SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')) AS past_limiter,
       SUM(s.gate = 'wall2_denied') AS w2_denied,
       SUM(s.gate IN ('admitted_fs', 'cart', 'inventory', 'cart_limit')) AS reached_cart,
       ROUND(100.0 * SUM(s.gate IN ('admitted_fs', 'cart', 'inventory', 'cart_limit'))
             / NULLIF(SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')), 0), 1) AS reached_pct,
       SUM(s.gate = 'cart') AS carts,
       SUM(s.gate IN ('wall1_limited', 'wall1_keyless')) AS wall1_blocked
FROM shots s
GROUP BY 1
ORDER BY past_limiter DESC, cred_source;
