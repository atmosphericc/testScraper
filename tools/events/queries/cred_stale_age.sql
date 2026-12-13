-- cred_stale_age: FX-1120-STALE readout (2026-11-20, pre-registered). Of the shots that carried a set from the
-- bank's STALE tier (cred_source banked_stale; the fresh tier was empty, so these would otherwise have been
-- page_signed), how did Shape treat them BY SET AGE -- and where does acceptance die?
--
-- bucket        bank_age_s of the replayed set (the REPLAY line's age=Ns). a<300 = a set evicted from the fresh tier
--               by CAPACITY while still inside the cap (the stale tier keeps those too; rare, simulated ~0.2%) --
--               it is a fresh-equivalent set, not an aged one, so judge the age question on the b..f buckets.
-- shots         banked_stale shots in the bucket (incl. edge-429s, which never reached Shape)
-- past          shots past the edge limiter = the ones Shape actually scored
-- w2_denied     keyless 401 at the SSX hop (the Shape rejection)
-- reached       reached the cart service (admitted_fs / cart / inventory / cart_limit)
-- reached_pct   reached / past
-- carts         gate = cart
-- harsh         anything other than 401/429/424/201/200/400 on a past-limiter shot (403 / 431 / 503 ...) -- the KILL signal
--
-- READOUT per bucket (needs past >= 10 to read): reached_pct clearly above page_signed's ~0.4% = the age still works;
-- ~0% = Shape rejects sets of that age. The control rows (page_signed, banked_replay) come from `q.py cred_wall2`.
SELECT CASE WHEN s.bank_age_s < 300  THEN 'a<300 (capacity-evicted, inside the cap)'
            WHEN s.bank_age_s < 600  THEN 'b300-600'
            WHEN s.bank_age_s < 900  THEN 'c600-900'
            WHEN s.bank_age_s < 1800 THEN 'd900-1800'
            WHEN s.bank_age_s < 3600 THEN 'e1800-3600'
            ELSE 'f>=3600' END AS bucket,
       COUNT(*) AS shots,
       SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')) AS past,
       SUM(s.gate = 'wall2_denied') AS w2_denied,
       SUM(s.gate IN ('admitted_fs', 'cart', 'inventory', 'cart_limit')) AS reached,
       ROUND(100.0 * SUM(s.gate IN ('admitted_fs', 'cart', 'inventory', 'cart_limit'))
             / NULLIF(SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')), 0), 1) AS reached_pct,
       SUM(s.gate = 'cart') AS carts,
       SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')
           AND s.status NOT IN (200, 201, 400, 401, 424, 429)) AS harsh
FROM shots s
WHERE s.cred_source = 'banked_stale'
GROUP BY 1
ORDER BY 1;
