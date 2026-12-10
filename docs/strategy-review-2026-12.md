# Strategy review (December 2026): what to change, and what not to

A fresh look at Version 5.0.0 (Same-Day Breakout), from the code down. Every
number here comes from replaying the rules on real QQQ, TQQQ and SQQQ
five-minute bars (Feb 2019 to Dec 2026, 1,981 sessions). The signal is at a
bar's close and the fill is at the next bar's open, with 0.03% cost per side
unless stated. Past results do not promise future ones.

## 1. The rule, stated plainly

Once an hour, at 10:30, 11:30, 12:30, 13:30, 14:30 and 15:30 ET, look at QQQ's
last five-minute close:

| QQQ close is…                 | Hold     |
|-------------------------------|----------|
| above the upper band          | TQQQ     |
| below the lower band          | SQQQ     |
| between the bands             | nothing  |

Sell everything at 15:55 ET. Each entry uses the whole account. A stop rests
8% below the fill, and new entries stop for the day after an 8% loss.

The bands are `max(open, prev close) × (1 + sigma)` and
`min(open, prev close) × (1 − sigma)`. Sigma is the average size of the move
away from the open at that time of day over the last 14 sessions.

**The VWAP part of the exit never decides anything.** The code exits a long
when the close is below `max(UB, VWAP)`. That line runs only after "close
above UB" has already been ruled out, so the close is at or below UB, and the
condition is true whatever VWAP is. Shorts work the same way. Replays with and
without VWAP give the same trades (22.9% CAGR, −18.9% max drawdown both ways).
The code is left as it is because it matches the reference, but the table
above is the whole rule.

## 2. Is there a better version of the signal? No

I tested 324 variants:

- decision every hour, every 30 minutes or every 15 minutes;
- lookback of 10, 14 or 20 sessions;
- band width of 0.8×, 1.0× or 1.2× sigma;
- exit at the band, at VWAP, or at band-or-VWAP;
- shorts on or off;
- a 200-day trend filter on or off.

Each variant was ranked on 2019–2022 only, then tested on 2023–2026, data it
never saw.

| Config                                    | 2019–22 CAGR / DD | 2023–26 CAGR / DD (unseen) |
|-------------------------------------------|-------------------|----------------------------|
| **Live (hourly, 14, 1.0, band, shorts)**  | 28.0% / −17.7%    | **18.1% / −18.9%**         |
| Best in-sample (half-hourly, 10, 1.2, VWAP)| 45.7% / −12.4%   | 11.9% / −26.0%             |
| 4th best in-sample (hourly, 10, 1.2, VWAP)| 34.8% / −14.0%    | 16.3% / −26.1%             |
| Half-hourly, otherwise live               | —                 | 21.2% / −24.0%             |
| Every 15 minutes                          | —                 | 4.4% / −28.0%              |
| Long only                                 | —                 | 16.5% / −10.7%             |
| 200-day filter                            | —                 | 10.0% / −11.2%             |

None of the 12 best in-sample variants beat the live rules on unseen data.
The variants that looked best on the past were the ones fitted to its noise.
**The signal stays as it is.** Checking more often hurts: every 15 minutes
cuts the win rate to 32% and the CAGR to about 5%, because fees and whipsaws
outrun the trend.

Long-only is the only real alternative. On 2023–2026 it gave up 1.6 points of
CAGR for half the drawdown. Shorts stay on because the goal is growth.

## 3. Where the edge actually is

**Costs.** Going from 0.03% to 0.06% per side cuts CAGR from 22.9% to 12.1%.
That is a bigger effect than any change to the signal. The engine trades the
two most liquid leveraged Nasdaq ETFs with market orders at the next open,
and it should stay that way. The thing to watch is real slippage: the fill
price against the close the decision was made on. Both are already in the
engine journal (`entry_filled` and the decision record).

**Size.** On average a session returns +0.092%, with a standard deviation of
1.49%. The worst session lost 8.7% and the best gained 31.3%. The table shows
what the same trades would give at different sizes ("1x" means the whole
account in TQQQ or SQQQ, which is already 3x exposure to QQQ):

| Exposure | CAGR  | Max drawdown |
|----------|-------|--------------|
| 0.5×     | 11.5% | −9.7%        |
| **1.0× (live)** | **22.7%** | **−18.9%** |
| 1.5×     | 33.4% | −27.4%       |
| 2.0×     | 43.3% | −35.4%       |
| 3.0×     | 59.6% | −49.5%       |

The growth-optimal size (Kelly) is about 4× the live size, so the engine is
under-sized for growth, not over-sized. It cannot go bigger yet: accounts
under $2,000 get no margin, so 1× (all buying power) is the most the broker
allows, and the engine already uses all of it.

**The one upgrade that is earned:** above $2,000 of equity, margin becomes
available, and sizing at up to 1.5–2× buying power is justified by the
numbers above. That change should be made when the account gets there, not
before, and as its own tested release.

**Uptime.** The host restarts the container on its own after a reboot
(`restart=unless-stopped`, Docker enabled at boot), and its clock is
NTP-synced. If the host is down at 15:55, the 8% DAY stop still protects the
position until the close. The engine sells any leftover position at the next
open after it comes back. A missed session costs only that day's expected
+0.09%. A position stuck overnight is the real tail risk, and keeping the
host powered and online is the cheapest protection there is.

## 4. Crystal-clear goals

- **Process goal (checked every day):** at each of the six decision times the
  engine logs what it saw (close, UB, LB) and what it did, and it is flat by
  15:55. Any day where those do not hold is an incident to fix.
- **Edge goal (checked monthly):** live trades should look like the replay.
  That means about 13 round trips a month, about 45% winners, and average
  slippage of 0.03% or less per side. If slippage runs higher, fix execution
  before anything else.
- **Money goal:** $1,000. At the historical 22.7% a year with no deposits,
  multiplying an account by 11 takes about 11–12 years. Deposits shorten that
  directly; trading alone cannot. The best two weeks in eight years
  (April 2025) multiplied the account by 1.37, and the best three months by
  1.50. More trades make it worse (see the 15-minute row). More size helps
  only once margin opens at $2,000 (section 3).
