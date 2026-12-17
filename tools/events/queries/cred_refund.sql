-- cred_refund: FX-1217-REFUND readout (2026-12-17, pre-registered). Per run and credential source, how did the
-- shots that carried a REFUNDED set (cred_source banked_refund: a set whose earlier shot the edge limiter refused,
-- sent again inside the replay cap; banked_stale covers refunded sets that aged into the stale tier) fare against
-- the controls (banked_replay = never-used fresh set, page_signed = no set)?
--
-- shots          every shot of the source in the run (incl. edge refusals, which never reached Shape)
-- past_limiter   shots past the edge limiter = the ones Shape actually scored
-- shape_denials  keyless 401 at the SSX hop (the Shape rejection)
-- carts          gate = cart
--
-- READOUT: banked_refund past_limiter >= 20 AND shape_denials clearly below past_limiter (a refunded set that
-- Shape accepts at a rate near banked_replay) = KEEP; shape_denials ~= past_limiter = the refunded set is burned
-- by the limiter-refused send (the "probably not spent" inference is false) = KILL (TARGET_HARVEST_REFUND_LIMITED=0).
SELECT s.run_id,
       COALESCE(s.cred_source, '?') AS cred_source,
       COUNT(*) AS shots,
       SUM(s.gate IN ('wall2_denied', 'admitted_fs', 'cart', 'inventory', 'cart_limit')) AS past_limiter,
       SUM(s.gate = 'wall2_denied') AS shape_denials,
       SUM(s.gate = 'cart') AS carts
FROM shots s
GROUP BY s.run_id, 2
ORDER BY s.run_id, shots DESC, cred_source;
