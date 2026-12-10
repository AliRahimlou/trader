# Version 5.0.0 · Same-Day Breakout

Version 5.0.0 replaces the strategies that trade with one engine: **Same-Day Breakout**, a QQQ
five-minute signal traded through TQQQ (long) and SQQQ (short). Socrates and the 4H Range
Reversal crypto engine no longer submit entries; their worker loops are not started.

**This is not a guarantee of returns.** The numbers below come from a historical backtest of
the reference code. Live fills, IEX-vs-SIP data differences and costs will differ, and the last
12 months of the backtest were modest.

## What it does

- **Signal (QQQ, 5-minute bars keyed by start time, full regular sessions only).** For each day:
  `open` = the 09:30 bar's open, `prev_close` = the previous session's last close, `sigma` = the
  average absolute move from the open at the same time of day over the previous 14 full sessions.
  Upper band `UB = max(open, prev_close) × (1 + sigma)`, lower band
  `LB = min(open, prev_close) × (1 − sigma)`, and the session VWAP.
- **Decisions at bar completion**, in this order: close above UB → long (TQQQ); else close below
  LB → short (SQQQ); else a long exits when the close is below `max(UB, VWAP)` and a short exits
  when the close is above `min(LB, VWAP)`; otherwise keep. A long↔short change sells the current
  ETF fully (cancelling its stop first and waiting for the fill) and then buys the other with fresh
  buying power. Same-day re-entries are allowed.
- **Decision times: 10:30, 11:30, 12:30, 13:30, 14:30 and 15:30 ET (bars starting 10:25 … 15:25).**
  See "Decision schedule" below — this is what the reference code does, not the half-hourly
  schedule described in the build prompt.
- **Everything is flat by 15:55 ET.** A market sell is sent five minutes before the close
  regardless of the signal path or data. A position found after the close or on a later day is
  sold at the next open. Nothing is held overnight.
- **Size:** each entry buys `min(buying power, equity) − $0.05` (rounded down to the cent) as a
  fractional market order, read fresh from Alpaca just before the order; no margin, no martingale.
- **Catastrophic stop:** after each fill a DAY stop-sell rests at `fill × 0.92` for the held
  quantity. It is cancelled (and the cancel confirmed) before any software sell.
- **Daily loss stop:** realized loss today ≥ 8% of the start-of-day equity → no more entries today.
- Configuration (environment, optional): `PIVOT_BREAKOUT_SHORTS` (default on),
  `PIVOT_BREAKOUT_SCHEDULE` (`reference` default, `half_hourly`), `PIVOT_BREAKOUT_LIVE_FEED`
  (default `iex`), `PIVOT_BREAKOUT_HISTORY_FEED` (default `sip`).

## Backtest (engine replay on real prices, 5-minute bars, all equity per trade)

The live engine's own signal code (`pivot/breakout.py`, `simulate_session`) was replayed over
Alpaca SIP QQQ 5-minute bars from 2019-02 to 2026-12-09, with each trade priced on the actual
TQQQ or SQQQ 5-minute open at the entry and exit bars. On 1,953 of 1,972 sessions it made exactly the
same trades as the original research backtest; the 19 differences are sessions where the research
script used incomplete bars or a half-day close that the engine deliberately skips.

| Variant | Cost per side | CAGR | Max drawdown |
| --- | --- | --- | --- |
| Long + short (default), engine replay | 0.03% | 22.9% | −18.9% |
| Long + short, engine replay | 0.06% | 12.1% | −24.7% |
| Long only, research backtest | 0.03% | 16.0% | −12.9% |

Engine replay by year at 0.03%: 2019 −15%, 2020 +72%, 2021 +37%, 2022 +29%, 2023 +37%, 2024 +7%,
2025 +22%, 2026 (to Dec 9) +9%. Long + short trades about 153 times a year. Costs matter: doubling
the per-side cost roughly halves the CAGR. Past results are not a guarantee. `research/breakout_backtest.py`
re-runs the strategy offline from a JSON file of 5-minute bars using the same signal functions as the
live engine; its unit tests use synthetic data only.

## Order safety

- Every decision is written to the database **before** any order; each order has a deterministic
  client order ID (`sdb-<decision>-<L|S>-<operation>`) that is claimed durably before the request,
  so a retry or restart can never send a second entry for the same decision.
- A request whose answer was lost is looked up by its client order ID; after 60 seconds of
  "not found" and no new exposure it is recorded as never reached.
- Unknown order state, a partial fill, a rejected protective stop or sell, or any mismatch between
  the broker and the ledger opens a durable incident: **no new entries for the rest of that day**,
  while exits, the stop and the 15:55 flatten keep running.
- The account must hold only this engine's position (one of TQQQ/SQQQ). Any other position or
  open order blocks entries and raises an alert.
- On every worker start the engine reconciles with Alpaca first: a recorded or unrecorded
  TQQQ/SQQQ position is re-attached (its stop re-placed if missing) during the session, or sold
  if it is past 15:55 or from an earlier session; orphaned `sdb-` orders are cancelled. A restart
  between 15:55 and 16:00 flattens immediately.
- Decisions, order submissions/fills/cancels, incidents and the startup reconciliation are
  written to stdout as one-line JSON (container logs).
- Entries are blocked when Live money is Off, the connected account differs from the saved
  account, the account is flagged as a pattern day trader with equity under $25,000, a decision is
  more than about 2 minutes old, required bars are missing, or an app update holds entries.

## Deployment and permissions

- The saved Live money switch, account binding and permission token are unchanged by the upgrade
  from 4.6.1 (`d8f8f58`): the engine never writes them, the execution policy version is kept,
  and readiness reports `review_required: false`. **If Live money was On under 4.6.1, the
  Same-Day Breakout engine trades as soon as 5.0.0 starts.**
- `/api/health` and `/api/deployment-readiness` keep their shape; deployment protocols
  `entry-gate-v1`, `ny-session-two-v1` and `entry-hold-v1` are unchanged. The engine's open trade
  counts as an active trade, so the updater waits for it to finish. The old two-entries-per-session
  allowance does not limit this engine; the protocol is still reported for updater compatibility.
- New endpoint `GET /api/breakout` (also `snapshot.breakout`): phase, schedule, next decision,
  levels, last decision, position, today's trades and P&L, blockers, incidents and a read-only goal
  tracker (`goal`: target $1,000, equity, progress, net deposits from Alpaca CSD/CSW activities
  since 2026-04-02, trading P&L since start). The dashboard shows a Same-Day Breakout card with a
  "$X of $1,000" progress bar. The goal never affects trading.

## Known limits — read before relying on it

- **Decision schedule.** The reference's decision test, `(hm+5) % 100 in (0, 30) and hm >= 955`
  on HHMM start keys, only matches bars starting at HH:25, so the reference — and the backtest
  numbers above — decide **hourly at 10:30 … 15:30**, not every 30 minutes from 10:00 as the build
  prompt describes. The default follows the code that produced the numbers. `half_hourly`
  (10:00, 10:30, …, 15:30) is available but has not been backtested.
- **Previous close.** The backtest uses the previous full session in its dataset; live uses the
  previous calendar session's close. They differ after half days (about three days a year).
- **Data.** Live decisions use Alpaca's free IEX feed; history and the backtest use SIP. IEX bars
  can differ from consolidated bars, so live signals can differ from the backtest.
- **Pattern day trading / settlement.** Only Alpaca's `pattern_day_trader` flag is checked; day
  trade counts and cash-settlement rules are not modelled. Frequent same-day round trips in a small
  margin account can trigger restrictions.
- A TQQQ/SQQQ position of unknown origin found during the session is adopted and managed (stop,
  signal exits, 15:55 flatten) rather than sold immediately; an incident is recorded and entries
  stop for the day.
- Socrates and crypto code, settings and history remain in the repository and database but are
  not scheduled. The Live money dialog still lists the Socrates rule text because the stored
  policy version is deliberately unchanged; the snapshot summary leads with the Same-Day Breakout
  rules. The Socrates input archive, observation and VIX loops no longer run.
- Not built in this release: a nightly IEX-vs-SIP self-check, a performance scorecard and any
  periodic re-fit of parameters.
