# Review Fix Plan — Personal AI Stock Advisor

Temporary execution tracker created after the review-only audit at backend
`bc65660407dd588686fcf0fe17ce20927349fc5f` and frontend
`408534b8e7717ba34cb3edd0b7447a9ba2e12b1c`.

**Protocol:** complete phases in order. Commit each phase. The user runs the
EC2 test block and returns output. Only mark a phase COMPLETE after the output
is validated. Update relevant docs after each completed phase. After Phase 4
(continued development) and final validation, delete this tracker in its own
commit.

**Scope rule:** Phases 1-3 are defect fixes from the review. Phase 4 is new
roadmap development (#103-#105) only after all fixes. Do not mix new roadmap
features into the fix commits.

## Current status

| Phase | Scope | Status |
|---|---|---|
| 1 | Scoring, price-data, and seed correctness | AWAITING EC2 VALIDATION — committed `cbb650f` |
| 2 | Evaluator, promotion, liveness, and ops correctness | AWAITING EC2 VALIDATION — committed `97bda82` |
| 3 | Frontend contracts, state, deployment, and feedback integrity | AWAITING EC2 VALIDATION — backend `6ff2beb`/`ab189db`/`bf9e662`, frontend `d445115`/`c3be12b`/`ea46c14` |
| 4 | Continued development: #103, #104, #105 | PENDING (not started) |

## Phase 1 — Scoring, price-data, and seed correctness

### Fixes

- [x] **F1.1 — #99 relative strength dead in v4/v5/v6 (CRITICAL).**
  `suggestion_engine.build_buy_snapshot` only loads benchmark histories for
  `signal_set == "v3"`; `scoring_service.score_candidates` only computes
  benchmark returns for v3. Cumulative v4-v6 consequently emit RS as `None`.
  Load/compute for every signal set that includes RS (v3-v6), including the
  direct `score_candidates` path.
- [x] **F1.2 — #101 downside deviation formula.**
  Replace stdev-of-negative-subset with target downside deviation over all
  returns, `sqrt(mean(min(r, 0)^2)) * sqrt(252)`, so persistent losses are
  penalized and a steadily falling series cannot score zero.
- [x] **F1.3 — #102 volume surge row alignment.**
  Do not compress away missing volume rows. Latest session must be the latest
  price row; if its volume is unavailable, return `None`. Require 21 valid
  consecutive sessions for the current/20-day calculation, not a compressed
  subset.
- [x] **F1.4 — Price-series correctness.**
  Use `adj_close` (fallback `close`) for return, 52-week, risk-adjusted,
  volatility/drawdown, relative-strength, and benchmark calculations so
  splits/bonuses do not create false price moves. Preserve OHLC for any
  price-level display/alerts. Fix `_df_to_rows` so NaN/NA volume does not drop
  an otherwise valid OHLC row and NaN adj-close is not persisted.
- [x] **F1.5 — EOD batch fallback.**
  `price_service.fetch_daily_prices` currently logs "falling back to
  per-ticker" but skips the batch. Implement the actual per-ticker fallback.
- [x] **F1.6 — Max-drawdown window.**
  Use the full loaded 252-session window for max drawdown while keeping the
  63-session volatility/downside-deviation window; document/test the split.
- [x] **F1.7 — Seed promotion safety and shadow cap.**
  A seed rerun must never undo an Engine Lab promotion, leave two champions,
  or resurrect a retired desired variant. Preserve the current live champion;
  if it is not the seeded `champion` slug, expose the default as a versioned
  challenger. Retire extra/obsolete shadows so the registry has at most one
  champion per direction and at most `SHADOW_VARIANTS_MAX=3` shadows. Keep
  dry-run side-effect free.
- [x] **F1.8 — Stale scoring comments/metadata.**
  Update v3-only benchmark comments, signal extraction docs, and group
  descriptions that omit v2-v6 inputs. Remove or justify dead extracted fields.

### Historical-outcome decision (required before commit)

Production read-only check: **40 of 395** matured 90-day outcomes differ by
>0.5pp when computed from adjusted rather than raw prices. **Decision: A (approved 2026-12-23).** Leave `price_at_*`, `nifty_at_*`,
and `excess_return_*` history unchanged. New signal/benchmark calculations
use adjusted prices. Do not silently mix; any future historical migration B
requires separate design approval, a versioned migration, and regenerated
evaluation evidence.

### Tests to add/update

- v4, v5, and v6 direct `score_candidates` calls receive benchmark data and
  produce non-null RS when histories exist; v3 still works; v1/v2 do not.
- `build_buy_snapshot` loads benchmark histories for a v6 config and shares
  them with v5 shadow scoring.
- Known-value downside-deviation tests, including persistent -1% daily series
  and rising series.
- Missing latest volume returns `None`; middle gaps return `None`; complete
  21-session data gives the correct ratio.
- Adjusted-close selection, close fallback, NaN volume/adj-close handling,
  and per-ticker batch fallback.
- Seed tests: normal state is one champion + three shadows; rerun after a
  promotion preserves the promoted champion; retired variants stay retired;
  extra shadows are retired; dry-run writes nothing.

### Acceptance

- Full backend pytest + datetime hygiene pass.
- Targeted Phase 1 tests pass.
- Seed dry-run output has no writes.
- Production-data verification SQL/Python check confirms v6 RS is present on a
  newly generated snapshot/run after deploy (or an in-process scoring check if
  a full Sunday run is not practical).

## Phase 2 — Evaluator, promotion, liveness, and ops correctness

### Fixes

- [x] **F2.1 — #93 rank-IC alignment.**
  Build `(score, excess)` pairs together and drop incomplete pairs before
  `spearman_ic`; never independently filter the two series.
- [x] **F2.2 — Deterministic bootstrap.**
  Sort paired keys before generating the pair list so fixed-seed bootstrap is
  reproducible across processes and `PYTHONHASHSEED` values.
- [x] **F2.3 — Ambiguous same-day runs.**
  Detect multiple distinct `suggestion_run_id`s for a variant/day and exclude
  that ambiguous day from pairing rather than silently mixing reruns/retries.
- [x] **F2.4 — Direction-safe retirement and champion version.**
  Scope auto-retire updates by direction and check matched count. Resolve
  `champion_scoring_version` from the direction's live champion, not hard-coded
  `_id == "champion"`.
- [x] **F2.5 — Gate-enforce promotion.**
  `promote_variant` requires the latest evaluation for that exact
  `(variant, direction)` to have `decision == "promote"`. No evaluation or a
  non-promote decision returns 409. The UI remains user-only; evaluator never
  auto-promotes.
- [x] **F2.6 — Signal-liveness false-negative fix.**
  Restore zero-spread detection for news except at legitimate neutral
  baselines (velocity 1, count/sentiment 0), so a present constant non-neutral
  value is caught while quiet weeks remain healthy. All-missing remains inert.
- [x] **F2.7 — Dead-gate and F4 reliability.**
  Do not infer a dead gate from all-skipped evaluations. Any signal-health
  evaluation exception must produce an F4 anomaly; never send a healthy mail
  that says a failed evaluation was healthy.
- [x] **F2.8 — Manual diagnostic semantics.**
  `check_signal_health.py` is manual-only now: remove orphan heartbeat writes
  and make help text truthful. Clarify `evaluate_variants --dry-run` writes no
  evaluation/retirement but still records operational heartbeat if used as a
  cron dry-run.
- [x] **F2.9 — Shadow/no-notify consistency.**
  Fix stale comments saying shadows create no outcomes. Make
  `run_weekly_suggestions --no-notify` truthfully suppress all outcome writes
  (champion and shadow) and the digest; scheduled cron retains shadow
  forward-scoring. Docstrings/help match actual behavior.
- [x] **F2.10 — Outcome rank-IC audit regression.**
  Add explicit regression coverage that missing scores/excess never misalign;
  retain the already-correct paired appends in `compute_system_performance`.
  If historical adjusted-price migration (B) is approved, document and test
  the controlled migration separately; never silently mix raw and adjusted
  outcome fields.

### Tests to add/update

- Missing middle score or excess produces the same IC as a correctly paired
  dataset.
- Same metrics/CI under multiple `PYTHONHASHSEED` values.
- Duplicate runs on one day are excluded from pairing.
- Retirement is direction-scoped; promoted champion version is resolved by
  status+direction.
- Promotion without evaluation or with keep_shadow/insufficient_data is 409;
  a promote decision succeeds.
- Constant non-neutral news is inert; neutral news and all-missing behavior
  remain correct.
- F4 evaluation exception adds an anomaly; all-skipped gates are not dead.
- `--no-notify` writes no champion or shadow outcomes; scheduled cron still
  creates tagged shadow outcomes for forward scoring.

### Acceptance

- Full backend pytest + datetime hygiene pass.
- Repeated evaluator runs produce byte-identical decision metrics on a fixed
  fixture.
- No regression in existing #93 promote/retire rule tests.
- `render_crontab --check` remains OK.

## Phase 3 — Frontend contracts, state, and deployment correctness

### Fixes

- [x] **F3.1 — Direction-aware feedback.**
  Add `direction` to `FeedbackPayload`, send the current direction from the
  Suggestions page, and ensure sell feedback updates sell state/outcome and
  collapses the sell card. Keep backend default for backward compatibility.
- [x] **F3.2 — Null latest-run contract.**
  Backend returns HTTP 200 `null` when no run exists. Type and handle that
  truthfully, show the empty state, and keep Buy/Sell tabs visible so a user
  can switch away from an empty direction. Remove the ineffective 404-only
  empty-state path.
- [x] **F3.3 — Per-direction run-in-progress state.**
  Replace one shared `running` boolean with server-authoritative per-direction
  polling and requested-direction mutation state so a buy run cannot
  clear/refetch/announce a sell run and vice versa.
- [x] **F3.4 — Accuracy sample labeling.**
  Display `rank_ic_samples` alongside/instead of total samples where Rank IC
  is shown, so the displayed N matches the statistic.
- [x] **F3.5 — Promotion-gate UI consistency.**
  Disable/hide promotion unless the latest evaluation decision is `promote`;
  explain why otherwise. Align the Engine Lab copy with the enforced backend
  rule.
- [x] **F3.6 — Money and deploy validation.**
  Remove binary floating-point accumulation in cost-basis difference (use
  integer paise or exact decimal arithmetic). `deploy.sh` must reject an empty
  Tailscale IP and use curl failure semantics so HTTP errors do not print a
  successful deploy.
- [x] **F3.7 — Frontend docs and lint migration.**
  Correct README claims about no-run handling, Engine Lab, AccuracyPanel,
  navigation, and query fan-outs where they are stale. Migrate `next lint`
  (removed in Next 16) to ESLint 9 flat config and add `eslint`/config dev
  dependencies.
- [x] **F3.8 — Direction-independent feedback persistence.**
  Preserve one `monitored_stocks` doc per ISIN while storing feedback action
  and timestamps per direction, so a sell action cannot erase buy exclusion
  state (or vice versa). Ignore watchlist rows in feedback/badge readers.
  Champion feedback must never relabel a later-written shadow outcome.
- [x] **F3.9 — Legacy feedback migration.**
  Add a dry-run-by-default, idempotent migration for existing shared feedback
  fields. Legacy data is interpreted as buy only (the historical frontend
  default); sell state is never invented. `--apply` requires separate approval.
- [x] **F3.10 — Lint-discovered regressions.**
  Remove effect-time state syncing in transactions/notes, hydration-safe theme
  mounting, impure render-time `Date.now`, and unsafe React Hook Form `watch()`
  usage. Use `useSyncExternalStore`, parent remount keys, and `useWatch`.

### Acceptance

- `npx tsc --noEmit --incremental false` passes.
- `npm run build` passes on EC2 via `~/deploy-ui.sh` where applicable.
- `npm run lint`, `npx tsc --noEmit --incremental false`,
  `npx tsc -p tsconfig.test.json --noEmit`, `npm test`, and `npm run build`
  pass.
- Manual/API-assisted checks confirm sell feedback is stored with
  `feedback_direction="sell"`, the sell card collapses, an empty sell direction
  retains navigation, and promotion is disabled until the gate passes.
- Cost-basis difference matches backend decimal output on a multi-adjustment
  fixture.
- Legacy feedback migration dry-run is reviewed before any `--apply`.

## Phase 4 — Continued development (after all fixes)

Do not begin until Phases 1-3 are marked COMPLETE. Re-read master_todo and the
then-current code before designing these as a new version/config, preserving
legacy baselines and the champion/challenger harness.

- [ ] **#103 — Sector-neutral normalization.**
  Normalize within sector where sample size permits, with a documented
  fallback for thin sectors. Avoid lookahead or changing sell semantics
  accidentally.
- [ ] **#104 — Sell-side small-universe normalization.**
  Replace all-50 behavior for <2 valid values/zero variance with an explicit
  absolute/rank-based fallback. This is a new roadmap fix, not part of the
  Phase 1 defect patch even though the defect was confirmed during review.
- [ ] **#105 — Sector-peer comparison in dossiers.**
  Provide peer P/E/P/B for the candidate's sector to the LLM prompt, with
  sample-size and missing-data handling; ensure digest/dossier failure paths
  remain clean.

## Verification log

| Date | Phase | Check | Result |
|---|---|---|---|
| 2026-12-23 | Baseline | Backend pytest | 271 passed |
| 2026-12-23 | Baseline | Datetime hygiene | PASSED |
| 2026-12-23 | Baseline | render_crontab --check | OK |
| 2026-12-23 | Baseline | Seed dry-run | PASS; writes nothing |
| 2026-12-23 | Baseline | Frontend production build | PASS |
| 2026-12-23 | Baseline | EC2 SSH | Timed out on Tailscale and EIP; EC2 checks pending user run |
| 2026-12-23 | Baseline | Production Mongo read | v6 champion; v5/v2/v1 shadows; v3 retired; v6 RS all-missing confirmed |
| 2026-12-23 | 1 | Backend pytest | 283 passed locally; EC2 pending |
| 2026-12-23 | 1 | Adjusted-price basis | New signal/benchmark calculations only; historical outcomes preserved (A) |
| 2026-12-23 | 1 | Datetime hygiene | PASSED |
| 2026-12-23 | 1 | Seed dry-run | PASS; no writes |