# Quant research: where the CSE is mispriced, and how to rebuild the model

Data to the 27 Nov 2026 close: 278 sessions (7 Oct 2025 – 27 Nov 2026), 294 ordinary shares,
6,728 timestamped announcements, 828 earnings releases, 257 dividend declarations, 816 directors'
dealing notices. Every number below is produced by `python -m research.run_all` from files in this
repository and saved in `research/output/` (file names in brackets).

## Summary

**Is the CSE mispriced?** Yes, in specific places:

| Mispricing | Size | Can a long-only investor capture it? |
|---|---|---|
| Rights entitlements trade far from their value | In-the-money SFIN rights traded up to **8 % of the share price below value**; out-of-the-money rights (CPRT, TAJ) traded well **above** value | **Yes**, for holders of the share, a few times a year. It is the closest thing to arbitrage found. |
| Bad news is priced slowly | After an earnings miss, **−2.7 %** over the next 40 sessions in less liquid stocks; after directors' related accounts sell, **−3.0 %** | As an **exit / avoid rule** (no short selling) |
| Prices fall by only half the dividend on the ex-date | +0.3 % to +1.3 % abnormal return on the ex-date | As a **timing rule** (don't sell just before the ex-date); a one-day capture loses ~3 % after costs |
| Limit-up days continue | After a first +25 % limit-up close, **+9.0 %** over 5 sessions (median +2.9 %) | Only by buying **during** the day before the stock locks; untested without intraday data, and risky |
| Large drops with no news bounce back | +5.1 % next day | Mostly bid-ask bounce: only a resting buy order earns it, not a next-day order |

**Does reacting faster pay?** Mostly not in the way the thesis assumes:
- **Timing of news:** 42 % of announcements and **90 % of earnings come out after the 14:30 close**. Prices adjust at the next morning's opening auction.
- **No drift after day one:** across 34 announcement types, none shows a reliable continuation of the first-day move (false-discovery control at 10 %). After share-split announcements (+13.9 % on day 0) the stock often opens straight at the +25 % cap with almost no shares trading.
- **Where speed could matter** is intraday: limit-up runs before they lock, rights mispricing as it happens, queue position at the cap, and resting buy orders under panic sellers. All four need intraday data and order handling the project doesn't have yet (§4, §8).

**The binding constraint is cost.** A round trip costs **3.0 % for the most liquid fifth of stocks and 5.5 % for the least liquid** once the bid-ask spread is counted (§2). The strongest statistical signal found, last week's reversal (IC −0.10, t −4.7), would cost about 3 % a week to trade. The lab and the live record count only the 2.24 % in fees.

**The current lab model needs three fixes:**
1. **CAPM expected returns** rank stocks by beta, and beta predicted returns with the wrong sign in this sample. The CAPM maximum-Sharpe portfolio was the worst rule out of sample: −20.6 %, with the highest costs.
2. **The weekly Ledoit-Wolf covariance** is beaten by a daily single-index model with a stale-price correction. The minimum-variance portfolio's realised volatility was 10.5 % against 12.9 %.
3. **Costs leave out the spread.**

**What to add, remove and change:**

| | Item | Evidence |
|---|---|---|
| **Add** | Rights-mispricing monitor and alert | §4.1 |
| **Add** | Red-flag exit rules: earnings miss, related-account director selling, CEO change, director retirement | §3 |
| **Add** | Per-stock cost model (fees + spread) in the lab, the record and every backtest | §2 |
| **Add** | Daily single-index risk model with a one-day lag | §6 |
| **Add** | A forward "signal record" that scores every candidate signal out of sample | §7 |
| **Add** | Intraday snapshots (one feed request a minute in market hours) on an always-on machine | §8 |
| **Remove** | CAPM (beta) expected returns and the maximum-Sharpe portfolio built on them | §6 |
| **Remove** | Directors' *buying* as a buy signal: no gain after disclosure | §3.3 |
| **Remove** | Book-to-price as a signal: no predictive power here | §5 |
| **Change** | Monthly re-optimisation into penalised, banded rebalancing: costs ran 7–14 % in 8 months | §6 |
| **Change** | Low volatility, size, liquidity and "no lottery stocks": a defensive risk preference, not proven alpha | §5 |

**Decisions needed from you** (the project rules require approval for method and data changes) are in §9.

## 1. Data, method and limits

- **Returns.** Total returns use confirmed corporate actions only. A window that spans an unconfirmed action is dropped for that stock (`research/panel.py`).
- **Benchmark.** The equal-weighted return of stocks in the same size tercile; ASPI as a check.
- **Event day 0.** The first close after publication. Announcements before 14:30 on a trading day count that day; later ones count the next session. Publication times come from each announcement's `createdDate`.
- **Windows.**
  - `react`: close(−1) → close(0), the first-day reaction.
  - `d5`, `d20`, `d40`: close(0) → close(+k), what an end-of-day reactor could still capture.
- **Statistics.**
  - t-statistics are clustered by the calendar week of day 0, because events bunch in results season.
  - Weekly signal tests use Spearman ICs with Newey-West t.
  - Benjamini-Hochberg controls false discoveries across the many tests.

**Limits.**
- **One market regime:** about 13.7 months, including a fall from April to September 2026 and an October rebound.
- **No order book, no intraday prices:** opens exist only from 2 Oct 2026.
- **Low power:** a t of 2–2.5 from 46 weekly observations is suggestive, not proof.
- **Results that survive the false-discovery control** are marked; treat the rest as hypotheses for the forward record.

## 2. Trading costs [micro_costs.csv]

Effective spread: Abdi-Ranaldo (2017) close-high-low estimator. Fees: 1.12 % per side (the lab's setting).

| Liquidity fifth | Median daily turnover | Median spread | Round trip (2 × fee + spread) |
|---|---|---|---|
| 1 (least liquid) | Rs 0.05 mn | 3.30 % | **5.54 %** |
| 2 | Rs 0.27 mn | 2.63 % | 4.87 % |
| 3 | Rs 0.91 mn | 2.06 % | 4.30 % |
| 4 | Rs 2.59 mn | 1.42 % | 3.66 % |
| 5 (most liquid) | Rs 12.6 mn | 0.79 % | **3.03 %** |

Any edge has to clear about 3 % per round trip in the most liquid stocks and 4–5.5 % elsewhere. That rules out most short-horizon trading. It favours low turnover, rare high-value events, and limit orders that earn the spread instead of paying it.

## 3. Does speed pay? News and price discovery

### 3.1 Earnings [events_earnings*.csv, robust_earnings_liquidity.csv]

- **Surprise measure:** EPS minus the same report's prior-year comparative, divided by the price before the release. The comparative matches our own year-earlier report in 85 % of checkable cases; most of the rest are restated for splits.
- **Sample:** 828 releases, 90 % after the close.

| Surprise tercile | Day 0 | Days 1–20 | Days 1–40 |
|---|---|---|---|
| Worst | **−0.99 %** (t −5.4) | **−1.25 %** (t −2.5) | **−2.08 %** (t −2.3) |
| Middle | +0.24 % | +0.19 % | −0.91 % |
| Best | **+1.89 %** (t 5.5) | +0.38 % | +0.42 % |

- **Good news is priced on day one; bad news keeps drifting.** That's what you'd expect when short selling is not available.
- **The drift is in less liquid stocks:** worst tercile −1.87 % over 20 sessions (t −4.0) and −2.74 % over 40. Among stocks with ≥ Rs 1 mn daily turnover it is not significant.
- **Use:** an exit / avoid flag, not a trade.

### 3.2 Dividends [events_dividends*.csv, events_exdividend*.csv]

**Declarations** (257):
- The day-0 reaction rises with the yield: **+2.75 % for the top yield tercile** (median 3.4 %, t 4.6). No drift follows.
- Declared increases (43) drifted **+3.27 % over 40 sessions** (t 3.7). Declared decreases (40) also rose. My "previous dividend" comparison can't tell interim from final dividends, so treat the increase result as unconfirmed.

**Ex-dates** (259 with both sessions traded):
- The price falls by a **median of 0.5 × the dividend**. Abnormal ex-day returns are +0.45 %, +0.66 % (t 3.0), **+1.26 % (t 5.7)** and +0.34 % by yield quartile.
- A buy-the-cum-close, sell-the-ex-close capture loses **−2.9 % to −4.0 %** after fees, spread and 15 % withholding (the withholding rate is an assumption).
- **Use:** holders shouldn't sell just before an ex-date. This is a timing rule.

### 3.3 Directors' dealings [events_dealings*.csv]

| Notices | Day 0 | Days 1–20 | Days 1–40 |
|---|---|---|---|
| Net buys (356) | +0.61 % (t 2.8) | −0.87 % (t −2.2) | +0.14 % |
| Net sells (460) | −0.71 % (t −2.6) | **−3.54 % (t −4.8)** | **−5.26 % (t −4.4)** |

**Robustness:**
- **Concentration:** HNB, MADU and MSL file 163 of the 460 sells.
- **Each company counted once:** −3.82 % over 40 sessions (t −2.4); 71 % of the 75 companies were negative.
- **First sell per company per 30 days:** −1.96 % (t −1.8).
- **By account:** the effect comes from **related accounts** (group companies, relatives): −3.07 % over 20 sessions (t −2.5), −3.00 % over 40 (t −2.0). Directors selling in their own name shows nothing.

**Use:**
- Related-account selling is an exit / avoid flag.
- Directors' buying is not a buy signal after it is disclosed. This confirms the earlier event study.

### 3.4 Every announcement type [events_categories_summary.csv]

Results that survive the 10 % false-discovery control:
- **Day-0 jumps:**
  - share sub-division announced **+13.9 %** (t 6.1, 22 events);
  - trading halted **+3.3 %** (t 3.5);
  - halt lifted **+3.1 %** (t 3.3);
  - cash dividend **+1.4 %** (t 5.6).
- **Drift over 20 sessions:**
  - directors' dealings **−2.5 %** (t −5.5);
  - CEO appointment **−5.1 %** (t −2.8, 49 events);
  - director retirement **−4.2 %** (t −3.1, 64 events).

**Continuation of the first-day move (the speed test):** no announcement type shows significant continuation. AGM approvals show a reversal (t −2.8).

**Timing of announcements:**

| Timing | Share | Mean absolute day-0 move |
|---|---|---|
| After the close | 42.2 % | 2.09 % |
| Closed day | 29 % | 3.48 % |
| Intraday (09:30–14:30) | 22.5 % | 2.34 % |
| Pre-open | 6.3 % | 3.31 % |

**The opening auction does the work.**
- **INME (11 Nov 2026):** a split notice at 16:31 was followed by two sessions locked at +25 % (open = high = low = close, 27 and 30 trades).
- **Dividends declared after the close** (Oct–Nov, 26 events): the open gapped **+1.8 %**, then open to close was −0.5 %.

A faster *end-of-day* system gains nothing here. Gaining would take queue position at the cap in the pre-open, or acting on the 22.5 % of news published intraday. Measuring that intraday part needs intraday data (§8).

## 4. Mispricings that don't need short selling

### 4.1 Rights entitlements [relval_rights.csv]

The daily feed has carried rights trading since 2 Oct 2026: CPRT, SFIN and TAJ. Each right subscribes one new share at the subscription price, so the right is worth at least (share price − subscription price).

| Right | Subscription | Share | Right | Value per right | Right price vs value |
|---|---|---|---|---|---|
| SFIN, 5 Nov | Rs 39.20 | 43.00 | 1.50 | 3.80 | **2.30 below (5.4 % of the share)** |
| SFIN, 6 Nov | Rs 39.20 | 45.00 | 2.20 | 5.80 | **3.60 below (8.0 %)**; still +1.2 at the day's worst prices |
| CPRT, 19–26 Oct | Rs 40.00 | 29.9–32.6 | 0.30–0.80 | below zero | overpriced: lottery tickets |
| TAJ, 13–20 Nov | Rs 28.00 | 25.8–28.1 | 0.30–2.10 | ≤ 0.10 | overpriced |

**The trade for a holder:** buy rights, subscribe, and sell the same number of existing shares, locking in the discount minus about 1.2 % in costs on the share sale. Without existing shares, the subscribed shares carry price risk until they are allotted.

**Rule:** sell out-of-the-money rights you are entitled to rather than letting them lapse.

Rights are rare (60 rights announcements in 16 months) and capacity is small, but this is the cleanest edge found. It suits a **daily (later intraday) monitor with alerts**. Check the ratio and subscription price against each circular. In the data the terms are read from announcement text and sit in the corporate-action review file.

### 4.2 Voting vs non-voting shares [relval_nx_switching.csv]

- **The gap:** non-voting (X) shares trade at a median 8–30 % discount to voting (N) shares. The gap swings 2–7 % around its 60-day average and pulls back with a half-life of 2–19 sessions.
- **The test:** switch to the cheaper class when the gap is beyond 1.5 standard deviations of its 60-day range, executing at the next day's close.
- **Before costs:** gross **+4.7 % mean, positive in 63 % of pairs**.
- **After fees and spreads:** **negative in every pair.** Each switch costs 2.3 % (HNB) to 8 % (TESS).
- **Verdict:** not viable at retail commission rates. Revisit only with institutional rates.

### 4.3 Limit-up days [micro_limit_up*.csv]

- **The cap:** closes cluster at **+25 %** (the daily cap; tick-size artefacts in sub-Rs 2 stocks excluded). 127 limit-up closes in 54 stocks.
- **What follows:**

| | Next day | 5 sessions | 20 sessions |
|---|---|---|---|
| All limit-up closes (127) | +8.2 % (t 6.0), 28 % hit the cap again | | |
| First limit-up of a run (85) | | **+9.0 %** (t 3.3) | +15.0 % mean, **median 0.1 %**: a few explode, most fade |
| Later days of a run (42) | | median −4.8 % | |

- **Tradability:** in 5 of the 7 cases with intraday fields, the stock traded **below the cap earlier that day**, and the next open gapped up a further ~10 %.
- **The intraday edge:** spot the stock before it locks. That needs intraday data, a ruleset that doesn't peek at the close, and acceptance of pump-and-dump risk.

### 4.4 Big moves with and without news [micro_news_vs_noise.csv]

- **Drops of 8 % or more with no announcement** (425): +5.1 % next day (t 8.1), +7.4 % over 20 sessions.
- **Rises without news, and moves with news:** neither continue nor reverse reliably.
- **Who it happens to:** the bounce is concentrated in illiquid, wide-spread stocks.
- **When it happens:** in the 60 daily-feed cases, the whole rebound came at the next open (gap +5.8 %), and open to close was −2.0 %. The low close was a sale into the bid.
- **The edge:** this belongs to a **liquidity provider with a resting buy order**, not to a next-day buyer. It is worth testing with trade-level data.

### 4.5 Market lead-lag [micro_autocorrelation.csv, micro_lead_lag.csv]

- **Daily autocorrelation:** ASPI 0.08; small-cap third 0.13 (stale prices).
- **Lead from large caps:** yesterday's large-cap return does **not** predict today's small-cap return (coefficient −0.29, t −1.7).
- **Small caps' own lag:** predicts (0.35, t 2.7), but the effect is about 0.1 % a day, far below costs.

## 5. Cross-sectional signals [factors_summary.csv, robust_*.csv]

The test, run every Wednesday:
- **Universe:** the lab's filters, giving 46 weekly cross-sections.
- **IC:** the Spearman rank correlation between a signal and the next week's (or next 20 sessions') return.
- **Top fifth:** its excess return over the equal-weighted universe, and the cost of the turnover needed.

| Signal | IC, 1 week | t | IC, 20 sessions | Survives FDR | Notes |
|---|---|---|---|---|---|
| Last week's return | **−0.103** | **−4.7** | −0.141 | yes | Reversal; top-fifth turnover 78 %/week, about 3 % cost each week |
| Size (log market value) | +0.063 | 2.5 | +0.089 | yes (1w) | |
| Illiquidity (Amihud) | −0.051 | −2.5 | −0.080 | yes | Liquid stocks did better |
| Volatility (60 sessions) | −0.092 | −2.4 | −0.144 | yes (1w) | Low volatility did better |
| Largest one-day gain in 60 sessions | −0.082 | −2.5 | −0.120 | yes (1w) | Lottery stocks lag |
| Dividend yield | +0.064 | 2.7 | +0.110 | yes | **Zero among payers**: it is payers vs non-payers, and even that isn't significant |
| Beta | −0.076 | −1.9 | −0.123 | no | Wrong sign for CAPM |
| Book-to-price | 0.006 | 0.4 | 0.009 | no | Nothing |
| Recent earnings surprise | 0.029 | 1.3 | 0.059 | no | |
| Momentum (26 weeks, skip 4) | 0.026 | 0.8 | | no | 30 weeks of data only |
| Directors' buying (90 days) | 0.008 | 0.6 | −0.019 | no | |

**Walk-forward check** [robust_walk_forward*.csv]:
- **The method:** every 4 weeks, select only signals that were significant on past data, combine them, and hold the top fifth.
- **What it picked:** nothing until July 2026. After that, consistently size, liquidity, low volatility and no-lottery (plus dividend yield from October).
- **Result:** over 5 periods it trailed the universe by about 1 point after costs (−1.7 % vs −0.6 %). It beat in the September fall (+5.8 points) and lagged the October rebound (−5.0 points).
- **Verdict:** these signals are a **defensive, low-risk tilt**, not demonstrated alpha.

## 6. Risk models and portfolio rules, out of sample [portfolio_*.csv]

The test reran the lab every 20 sessions from 17 Apr 2026 to 27 Nov 2026 (8 rebalances, 152 sessions):
- **Inputs:** only data available at each date.
- **Constraints:** the lab's (10 % per stock, 30 % per sector, liquidity caps for Rs 5 mn).
- **Costs:** at each rebalance, 1.12 % plus half the estimated spread on every weight change.

| Rule | Total return | Annualised volatility | Max drawdown | Costs paid |
|---|---|---|---|---|
| Minimum variance, lab covariance (weekly Ledoit-Wolf) | −18.8 % | 12.9 % | −20.5 % | 8.7 % |
| Minimum variance, 2-day Ledoit-Wolf | −12.7 % | 11.2 % | −16.1 % | 8.6 % |
| **Minimum variance, daily single-index + lag** | **−11.5 %** | **10.5 %** | **−13.8 %** | 7.0 % |
| Maximum Sharpe, CAPM expected returns (the lab's) | −20.6 % | 19.7 % | −26.7 % | **13.7 %** |
| Equal weight (universe) | −16.0 % | 19.0 % | −23.9 % | 5.0 % |
| Composite signals, top fifth (in-sample choice) | −4.5 % | 12.4 % | −14.0 % | 6.5 % |
| ASPI | −6.9 % | 12.5 % | −14.9 % | none |

Findings:
- **Risk model.** The daily single-index model with a one-day lag gave the calmest minimum-variance portfolio: 10.5 % realised volatility against 12.9 % for the lab's estimator. Stale prices make weekly sample covariances understate risk in illiquid names.
- **Expected returns.** CAPM ranks by beta. Beta had a negative IC in this sample, and the CAPM maximum-Sharpe rule was the worst on return, volatility, drawdown and cost.
- **Turnover.** Re-optimising every month churned holdings: 7–14 % of value went in costs in 8 months. The live lab rebalances quarterly with drift bands, which helps, but the optimiser itself needs a turnover penalty.
- **The composite's −4.5 %** uses signals chosen on this same data. The walk-forward version in §5 did not keep the edge.

## 7. The proposed model (v2)

1. **Data.** Keep the daily pipeline. Add:
   - `open` and `crossingVolume` (block trades) to the price history; both are already in the raw files;
   - after the close, each traded security's intraday trade list, building a trade-level history going forward;
   - intraday snapshots during market hours: `tradeSummary` (one request covers every traded security) and `approvedAnnouncement` (one request), every 60 seconds from 09:25 to 14:35, sequential, with the usual pause.

   **This needs an always-on machine.** This repository's scheduled GitHub runs started **6–8 hours late** (17:06–19:34 UTC against an 11:00 cron), so GitHub Actions cannot do anything time-sensitive.
2. **Signals, split by evidence:**
   - **Red flags (exit / avoid; apply now):**
     - earnings in the worst surprise tercile within the last 40 sessions;
     - related-account director selling within 40 sessions;
     - CEO appointment or director retirement within 20 sessions (weaker);
     - auditor's going-concern emphasis;
     - being in the second or later day of a limit-up run.
   - **Opportunity alerts (you decide):**
     - in-the-money rights below value by more than the costs, and out-of-the-money rights to sell;
     - ex-dividend hold reminders;
     - first limit-up ignition: research only until intraday data validates a rule.
   - **Defensive tilt (preference, not alpha):** size and liquidity, low volatility, no lottery stocks.
   - **Execution timing:** prefer buying after a down week and delay buys after an up week (the reversal signal).
   - **Retired:** CAPM beta, directors' buying, book-to-price.
3. **Expected returns.**
   - Zero by default, with red flags subtracting the measured drift.
   - Other signals enter as IC × volatility × z-score (Grinold), with the IC set from the forward record and shrunk toward zero (start ≤ 0.02).
4. **Risk.**
   - A daily single-index model with a one-day lag term and a lag-adjusted market variance.
   - Add sector factors once there is more history.
5. **Costs.**
   - Per stock: 2 × 1.12 % plus the estimated spread, plus a market-impact term once trade-level data exists.
   - Used in the optimiser, the live record and every backtest.
6. **Portfolio.**
   - Maximise α′w − λ·w′Σw − Σ cᵢ|Δwᵢ|, under the existing stock, sector, group and liquidity caps.
   - Quarterly rebalancing plus red-flag exits, with no-trade bands.
   - Minimum variance stays as the baseline; maximum Sharpe goes.
7. **Validation.**
   - A **signal record** logs every candidate signal daily and scores it as returns arrive (IC, top-minus-bottom, net of cost).
   - A signal joins the optimiser only after ≥ 26 weeks out of sample with t ≥ 2 after costs.
   - Every method change gets a new record series (`v2-…`), and the current series keeps running alongside for comparison.

## 8. What would make "faster" testable

The intraday edges in §4 can't be tested from end-of-day data:
- limit-up ignition before the lock;
- rights mispricing as it happens;
- queue position at the cap in the pre-open;
- resting bids under panic sellers;
- reaction to the 22.5 % of announcements published intraday.

**Three months of intraday snapshots would allow:**
- minute-level event studies for intraday announcements;
- an ignition rule judged on what was known at the time, with no peeking at the close;
- a fill model for limit orders (how often a resting bid 3–5 % below the market fills and what follows);
- the opening auction's real gap versus the previous close.

**Execution:** automatic orders need a broker that offers order entry by API, and checks of your broker's and the CSE's rules on automated trading. Until then, the system sends alerts and you place the orders.

## 9. Decisions for you

*December 2026:* decision 1 is built as a separate series (`cse/lab_v2.py`, METHODS.md §14) that starts only
when you merge it; v1 keeps running. Decision 3's red flags and rights monitor are on the Screener page,
hidden until you set `show_signals: true` in `config/screener.yaml`.

1. **Lab method changes** (new record series `v2`):
   - cost model with spreads (lab and record);
   - single-index risk model;
   - drop CAPM maximum Sharpe;
   - red-flag exits;
   - turnover penalty.

   The current `v1` series keeps running for comparison.
2. **Intraday collection.** It uses the same public API, but is a new collection mode (about 620 extra requests per market day, at the same politeness rules). It also needs an always-on machine: a small VPS (roughly US$5–10 a month) or a computer of yours.
3. **Alerts channel** for rights mispricing and red flags (email, Telegram or similar), and whether the site should show them publicly.
4. **Corporate-action confirmations.** Rights terms drive §4.1. 28 actions are pending in `config/corporate_actions_review.yaml`, including SFIN, which went ex unconfirmed on 16 Oct.

## Reproduce

```bash
pip install -r requirements.txt
python -m research.run_all          # about a minute; rewrites research/output/
```

| Code | What it does |
|---|---|
| `research/panel.py` | Returns panel and spreads |
| `research/events.py` | Event tables |
| `research/stats.py` | Event-study engine and tests |
| `research/study_events.py` | §3 |
| `research/relval.py` | §4.1–4.2 |
| `research/study_micro.py` | §2, §4.3–4.5 |
| `research/study_factors.py` | §5 |
| `research/study_portfolio.py` | §6 |
| `research/study_robustness.py` | §3.1, §5 robustness |
