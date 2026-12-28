# Version 5.1.1 · Crypto and stocks sharing one account

No trading rule, position size, saved permission or policy version changes.

## Fixes

- **Overnight crypto no longer cancels the stock day.** In time-share mode the
  Same-Day Breakout engine treated the app's own crypto position as foreign and
  recorded an incident, which blocks stock entries until the next day. The crypto
  engine's recorded position and orders are now recognised from its durable
  ledger. While they exist, stock entries wait (`crypto_handoff`); after the
  10:20 ET handoff they resume. Crypto the ledger cannot prove, on another
  account, or from a manual order is still foreign exposure and still blocks the day.
- **The paper lane records crypto setups.** It read a field the analyzer does not
  produce, so it could never open a paper trade. Each setup is traded on paper
  at most once.
- **A late previous-session closing bar is retried** inside the two-minute decision
  window instead of being cached for the day (from pull request 29).
- **The live card follows the Same-Day Breakout trade** and its last result,
  instead of the last Socrates trade (from pull request 29).
- **The backtest tool skips half days** that after-hours bars made look complete
  (from pull request 29).

The daily scorecard in pull request 29 is not included.

## Why the crypto fee check stays

Replays on Alpaca price history, run on December 27, 2026. Simulated, before tax,
and not a guarantee of future results.

- 120 fast rule and market combinations (BTC and ETH; 1, 5 and 15 minute bars;
  September 27 to December 27, 2026), including buying confirmed pivot lows:
  none made money at Alpaca's 0.25% per side, or at its 0.15% maker fee with
  every order assumed filled.
- An approximate replay of the live 4H Range Reversal rule over the same period,
  $15 per trade. Without the fee check: 273 BTC longs lost $20.29 and 232 ETH longs
  lost $16.71. With it: 6 BTC longs lost $1.27 and 11 ETH longs lost $0.48.
- The same replay for the three other supported coins. With the fee check: 9 SOL longs
  made $0.93, 4 XRP longs made $1.03 and 5 LINK longs lost $1.07, too few trades to
  show an edge. Without it: SOL lost $24.48 (309 longs), XRP $21.48 (297) and LINK
  $19.83 (265).
- 180 slower combinations (BTC, ETH and SOL; hourly, 4-hour and daily bars),
  0.30% per side: 11 made money in 2025-2026, and none was statistically
  distinguishable from luck.

## Known limits

- In time-share mode crypto must be sold by 10:20 ET each weekday, so rules that hold
  for several days cannot run beside the stock engine.
- If a crypto exit has not finished by a stock decision time, that decision is skipped.
