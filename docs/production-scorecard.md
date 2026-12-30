# Daily scorecard

The trading rules do not change. After pull request 37 shipped `GET /api/scorecard`,
this note records the display and the remaining reporting behaviour. It replaces
the scorecard section of pull request 29's unpublished 5.1.0 note. The current
[5.1.0 release note](production-v5.1.0.md) is the later dual-asset release and is
left unchanged.

About 20 minutes after each close the app replays the day with the engine's own
signal functions on full-market (SIP) five-minute bars, prices the replayed
trades on the real TQQQ/SQQQ bars, and compares them with the saved decisions
and trades. The page shows the result; `GET /api/scorecard?days=30` returns it.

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

Pull request 29 checked the scorer against the real ledger for the nine sessions
from 2026-12-10 to 2026-12-22: 54 of 54 decisions and 6 of 6 trades matched the
replay. That check was not repeated for this display change.

## Known limits

- The scorecard compares with completed bars, not every quote; an entry within the first seconds of a bar differs
  slightly from that bar's open even when everything works.
- The older daily trading review still covers only Socrates and crypto.
