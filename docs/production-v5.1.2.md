# Version 5.1.2 · Crypto buys only the best market

Owner decision, December 27, 2026: watch every selected market, but buy only the best one.

- **One crypto position at a time** (was two), across all selected markets.
- **Best first.** When several selected markets have a setup, they are ordered by net
  reward to net risk after both 0.25% fees, and the best is checked first. If it fails a
  live check (spread, price movement, tradability), the next best is tried on the next
  10-second cycle.
- **Same-candle comparison.** Each market's prices arrive separately, so an entry waits
  up to 30 seconds for the other selected markets' matching five-minute candle. The
  90-second signal deadline is unchanged.

Setups on different candles are not compared: an open position is never sold to switch
to a better setup.

The setup rule, fee check, purchase amount, stops, targets and the limit of two entry
attempts per New York session are unchanged. "Best" describes the setup's size relative
to fees and risk. It is not a prediction that the trade will win, and it has not been
shown to improve results.

## Owner action

The crypto policy is now `range-spot-execution-v3-best-market`. Crypto entries stay paused
until the new rules are reviewed in the app. Existing exits, the stock engine and the
global Live permission are unaffected.
