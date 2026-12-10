# Build prompt: Same-Day Breakout (one method, flat every night)

Paste everything below the line into a Claude Code session on this repository.

---

## Goal

Replace the current trading logic with **one** method, the **Same-Day Breakout**.

- Every trading day, watch the Nasdaq-100 (QQQ) in 5-minute bars.
- Buy TQQQ (3x Nasdaq-100) only when QQQ breaks **out of its normal intraday range**, meaning the move up is confirmed.
- Sell when the move fades or at 15:55 ET.
- Never hold overnight. Re-enter the same day whenever the rule fires again.
- Every trade uses 100% of buying power, so trade size grows automatically with the account.

Socrates (intraday QQQ/PSQ key levels) and the crypto range engine stay in the code but are **disabled for new entries** once this engine is enabled. Only one engine may manage the account.

## Why this method (evidence; keep in docs)

Backtest from Feb 2019 to Dec 9 2026:
- Alpaca SIP 5-minute bars, regular session only, half days skipped.
- Signals come from QQQ; fills use **actual TQQQ prices** at the next bar's open.
- 0.03% cost per side, re-entries allowed on the same day.

| Same-day rule (flat at close) | CAGR | Worst drawdown | Result |
|---|---:|---:|---|
| Buy at open, sell at close (QQQ) | -8.7% | -59% | loses |
| Buy dips below VWAP, sell at VWAP (3x) | -11% to -20% | -69% to -87% | loses |
| 5-minute RSI(2) "buy the bottom" (3x) | -60% | -100% | wipes out |
| 5-minute opening-range breakout (3x) | -4% to +1.5% | -39% to -49% | about zero |
| **Same-Day Breakout (below), real TQQQ** | **16.0%** | **-13%** | **positive in 7 of 8 years** |

Year by year for the Same-Day Breakout: 2019 -4%, 2020 +31%, 2021 +22%, 2022 +12%, 2023 +35%, 2024 +13%, 2025 +13%, 2026 YTD +8%. Capped at one trade per day instead: 13.7% CAGR.

- **Trades:** about 80 a year, roughly one trading day in four. A second trade happens on about 1 day in 20.
- **Wins:** 48% of trades win. The average win is +1.39% and the average loss -0.93%, so gains cover losses because winners are bigger, not more frequent.
- **Daily range:** worst day -5.6%, best day +31%.
- **At double costs (0.06% per side):** 10.5% CAGR, -15% drawdown, 2026 YTD +3%. Execution quality matters.
- **Source:** the rule follows Zarattini, Aziz & Barbon (2024), "Beat the Market: An Effective Intraday Momentum Strategy for the S&P500 ETF," simplified to long-only for a cash account.
- **Comparison:** buying the intraday "bottom" lost money in every variant tested. Riding a confirmed breakout is what showed an edge.

## Exact rules

**Data:** QQQ 5-minute bars, regular session 09:30–16:00 America/New_York. For each session:
- `open` = the 09:30 bar's open.
- `prev_close` = the prior regular session's last close.
- For each 5-minute bar time `t`: `sigma[t]` = mean over the **previous 14 full sessions** of `|close_at_t / that_session_open − 1|`.
- `UB[t] = max(open, prev_close) × (1 + sigma[t])`.
- `VWAP[t]` = session VWAP, `sum(typical_price × volume) / sum(volume)` over bars so far, where `typical_price = (high + low + close) / 3`.

**Decision times:** when the bars ending 10:30, 11:30, 12:30, 13:30, 14:30 and 15:30 complete (hourly; this is the schedule the backtest actually used), on full sessions only. Skip half days and any session with missing bars.

1. **Entry:**
   - Condition: flat and QQQ's bar close > `UB[t]`.
   - Action: buy TQQQ immediately with notional = **buying power − $0.05**, market order, `time_in_force=day`.
   - Re-entries the same day are allowed. Alpaca treats accounts under $2,000 as limited-margin (1x) accounts that may trade on unsettled funds, so there is no settlement wait. Verify `buying_power` before each order.
2. **Exit:**
   - Condition: holding, and QQQ's bar close < `max(UB[t], VWAP[t])`.
   - Action: sell the entire TQQQ position, market order.
3. **Forced exit:** at 15:55 ET, sell anything still held. Nothing is held overnight, ever.
4. **Persistence:** save every decision durably *before* sending an order: inputs, `UB`, `VWAP`, `sigma`, action and decision ID. Orders are idempotent per decision ID.

**Sizing ("bigger bets as we grow"):**
- Each entry uses 100% of buying power (1x, no leverage).
- Deposits and gains make the next trade larger automatically, and a loss makes the next trade smaller automatically.
- **Never** increase size to win back a loss: no martingale, no doubling down.
- No margin.

**Safety:**
- Reuse the existing durable order lifecycle and lost-request recovery (`pivot/execution.py`, `pivot/broker.py`).
- An unknown order state, partial fill or failed reconciliation means no new entries, a durable incident and an alert.
- The exit and 15:55 flatten must still run during an incident.
- **Daily loss stop:** if today's realized loss reaches 8% of start-of-day equity, no more entries today. The backtest's worst day was -5.6%, so this should never trigger in normal conditions.
- **Policy acceptance:** the global Live switch and owner policy acceptance apply. The policy version is `same-day-breakout-v1`, and the owner must accept it in the app before the first live order.

**Market data in production:**
- Real-time 5-minute bars come from Alpaca's free IEX feed, because SIP real-time costs $99/month.
- **Nightly self-check:** after 16:15 ET, re-run the day's decisions on SIP bars (free once 15+ minutes old) and record any decision where IEX and SIP disagreed.
- If disagreements exceed 1 in 10 decisions over 20 sessions, raise a readiness warning in the app.

## Self-teaching: bounded and owner-approved

- **Nightly scorecard** (`/api/breakout/scorecard` and a UI card):
  - each trade's entry and exit, P&L in $ and %, slippage vs. the bar open
  - running results vs. the backtest range and vs. QQQ buy & hold
  - IEX/SIP agreement
- **Quarterly re-fit, as a proposal only:**
  - Re-run the backtest (`research/breakout_backtest.py`) for lookback ∈ {10, 14, 20} sessions and decision interval ∈ {15, 30, 60} minutes.
  - Propose new parameters only if they beat the current ones on CAGR **and** max drawdown over the full sample **and** over the trailing 12 months.
  - The proposal appears as a new policy version that the owner accepts in the app. Never auto-apply: tuning on the same data it is scored on is how strategies overfit and blow up.
- **Out of scope:** shorts and inverse funds (the short side failed at realistic costs), leverage above 3x, options, overnight holds and crypto.

## Engineering requirements

- **New modules:**
  - `pivot/breakout.py`: pure signal functions (sigma, UB, VWAP, decision), unit-tested with fixed 5-minute fixtures. Cover half days, missing bars, the first 14 sessions, the 15:55 flatten and same-day re-entry.
  - `pivot/breakout_execution.py`: restart-safe state machine with idle → entry_pending → holding → exit_pending → done_for_day.
- **Reproducibility:** `research/breakout_backtest.py` reproduces the table above from Alpaca SIP 5-minute data, with real TQQQ prices and configurable costs.
- **Tests:** offline only, with the existing fake broker.
- **UI:**
  - Today's `UB`, VWAP and QQQ price on the 5-minute chart, plus the next decision time and the current state.
  - Today's trade, and P&L since start in $ and % vs. QQQ buy & hold.
- **Deployment:** follow `docs/allspark-hosting.md`. No secrets in git. Live stays off for this engine until the owner accepts `same-day-breakout-v1`.
- **Release note:** add a release note and update the README.

## What to expect (for the owner)

- Most days, about 3 in 4, the bot does nothing, because QQQ never breaks out of its normal range. That is the rule working.
- About half the trades lose a little. The money comes from the days when the Nasdaq runs and TQQQ triples the move.
- The backtest's 16% a year is an average, not a daily rate. The last 12 months were modest (about +8% in 2026 so far).
- At the current balance, the biggest lever on dollar growth is regular deposits. Every deposit is traded at full size automatically.
