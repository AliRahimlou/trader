# Version 5.1.0 · Daily scorecard and fixes

**The trading rules do not change.** Signal, decision times, size, 8% stop, 15:55 flatten, Live switch,
policy version and permission token are the same as in 5.0.0.

## Daily scorecard

About 20 minutes after each close the app replays the day with the engine's own signal functions on
full-market (SIP) five-minute bars, prices the replayed trades on the real TQQQ/SQQQ bars, and compares
them with the saved decisions and trades. The page shows the result; `GET /api/scorecard?days=30` returns it.

| Grade | Meaning |
| --- | --- |
| On plan | Every decision was made and the trades match the rules |
| Look closer | Live (IEX) prices led to a different trade than full-market prices, a fill was more than 0.15% worse than expected, or the exit reason differed |
| Problem | A decision or trade was missed or added against the engine's own signal, an incident was recorded, or a trade was still open |
| Live was off | The rules called for a trade while Live money was off |
| Half day / Not scored | The engine does not trade early closes / market data never became complete |

- It runs on the reporting thread, writes to its own file (`<audit database>.scorecard.sqlite3`) and only reads
  market history and the ledger. It cannot place, change or delay an order; a failure is shown on the card and retried.
- Days since the engine first read the market are filled in on the first run.
- Results are before fees. Below about 30 trades the card says that profit or loss is mostly luck.

Checked before release against the real ledger for the nine sessions from 2026-12-10 to 2026-12-22: 54 of 54
decisions and 6 of 6 trades matched the replay.

## Fixes

- **A late closing bar could cost a whole day.** If the previous session's last bar was missing when history was
  loaded, that result was kept all day and every decision was skipped. It is now an error: history is reloaded, and
  a decision retries inside its two-minute window.
- **The live card ignored the engine that trades.** It said "No open trade" and showed an old Socrates trade even
  while the Same-Day Breakout held a position. It now shows that trade: profit or loss, the next hourly check and the
  QQQ price that would sell it, the safety stop and the 3:55 PM exit.
- The breakout card printed the decision outcome as `[object Object]`, read the wrong setting name for the short side,
  and left yesterday's "trade finished" message up the next day.
- The page opens on Same-Day Breakout. Socrates and crypto stay under **View**, marked as not trading. The status line
  now reports the engine that trades, including when it stops checking in.
- **Backtest tool.** `research/breakout_backtest.py` counted recent half days as full sessions, because after-hours
  trades fill their 13:00-16:00 bars. That distorted the bands for the next 14 sessions. Early closes are now cut at
  13:00 and the previous close is the previous session's regular close, as in live trading.

Corrected tool, SIP five-minute bars, 2019-01 to 2026-12-22 (1,970 sessions, 1,203 trades, no stop modelled):

| Cost per side | CAGR | Max drawdown | Winning trades |
| --- | --- | --- | --- |
| 0.03% | 21.6% | −18.2% | 45% |
| 0.06% | 11.0% | −24.0% | 43% |

By year at 0.03%: 2019 −14%, 2020 +60%, 2021 +36%, 2022 +31%, 2023 +36%, 2024 +5%, 2025 +23%, 2026 (to Dec 22) +10%.
Past results are not a guarantee.

## Known limits

- The scorecard compares with completed bars, not every quote; an entry within the first seconds of a bar differs
  slightly from that bar's open even when everything works.
- Early closes in the offline tool follow the usual exchange pattern (July 3, the Friday after Thanksgiving,
  December 24). An unscheduled early close would need to be added. Live trading uses the broker calendar.
- The older daily trading review still covers only Socrates and crypto.
