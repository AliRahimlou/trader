# Version 5.1.0 · Dual-asset shadow lane and execution guardrails

Version 5.1.0 keeps Same-Day Breakout as the live equity engine and brings Alpaca
spot crypto (BTC/USD, ETH/USD) back beside it in **shadow/paper mode by default**.
Live crypto orders stay off unless the owner explicitly unpauses crypto **and**
sets `PIVOT_CRYPTO_MODE=live`. The saved Live money switch is never flipped by
this release.

Account equity near $93 is coordinated so the two engines do not collide.

## Capital coordination

`PIVOT_CAPITAL_MODE` (default `time_share`):

- **Time-share.** Same-Day Breakout has priority from 10:30 to 15:55 ET on
  weekdays. Crypto (shadow by default) runs overnight and on weekends. From
  10:20 ET crypto flattens so the 10:30 equity window is not starved.
- **Budget-split.** `PIVOT_EQUITY_BUDGET_PCT` and `PIVOT_CRYPTO_BUDGET_PCT`
  (defaults 70/30) cap each engine so both may run together. On a small account
  this is optional; time-share keeps the full balance with the active window.

## Shadow / forward-test lane

Simulated entries, exits, fills, slippage and fees are stored in SQLite
(`*.shadow.sqlite3`). Crypto spot fees are 0.25% per side. The lane never
submits broker orders.

`GET /api/shadow` is read-only and is the comparison surface for Pivot Scorecard
against backtests.

## Guardrails

- **Max slippage.** `PIVOT_MAX_SLIPPAGE` (default `0.003`) skips and logs an
  entry when live quote / expected fill drift exceeds the cap. `0` disables.
- **Close-on-stop.** Off by default. Set `PIVOT_CLOSE_ON_LIVE_OFF=1` to flatten
  open positions when Live money is turned Off. Leave it unset to keep the 5.0
  behaviour: Live Off stops new entries; the 15:55 ET flatten still runs.

## TradingView webhooks

`POST /api/webhooks/tradingview` accepts a shared secret
(`PIVOT_TRADINGVIEW_WEBHOOK_SECRET`, header, query or JSON `secret`) or an HMAC
SHA-256 signature (`PIVOT_TRADINGVIEW_HMAC_SECRET`, `X-Pivot-Signature`).
Unconfigured or unauthenticated requests are rejected. Valid alerts enter the
shadow lane only and cannot submit live orders.

## Unchanged live-engine invariants

Same-Day Breakout order-safety rules from 5.0.0 still apply: durable decisions
before orders, deterministic client IDs, incident lockout, TQQQ/SQQQ allowlist,
and the 15:55 ET flatten. Automated tests remain network-denied.
