# IBKR Paper Trading (TWS API via IB Gateway)

> Primary paper broker for this repo. Mock remains the offline default.

## Prerequisites

1. IB Gateway (or TWS) installed and logged in as **Paper Trading**
2. API Type: **IB API** (not FIX CTCI)
3. Configure → API → Settings:
   - Socket port (Gateway paper default **4002**)
   - Read-Only API **off** for order tests
   - Trusted IPs include `127.0.0.1`
4. Leave Gateway running while the app is connected

Passwords stay in Gateway. The app only needs host/port/clientId/(optional) account id.

## Settings

```bash
BROKER_PROVIDER=ibkr
BROKER_ENVIRONMENT=paper
ENABLE_BROKER_CONNECTION=true
# Orders still fail-closed until you arm:
# ENABLE_BROKER_ORDERS=true
# ENABLE_AUTOMATED_EXECUTION=true

IBKR_HOST=127.0.0.1
IBKR_PORT=4002
IBKR_CLIENT_ID=1
IBKR_ACCOUNT=DUR804020   # optional if only one managed account
IBKR_DEFAULT_EXCHANGE=SMART
IBKR_DEFAULT_CURRENCY=USD
IBKR_ALLOW_LIVE_PORTS=false
```

Live-looking ports `4001` / `7496` are refused unless `IBKR_ALLOW_LIVE_PORTS=true`.

## Market data

Set `MARKET_DATA_PROVIDER=ibkr` (and keep `ENABLE_EXTERNAL_DATA` /
`ENABLE_MARKET_DATA_COLLECTION` on) so collection and execution sizing use Gateway
quotes. Market-data polls use `IBKR_MD_CLIENT_ID` (default 11) so they do not
collide with the broker `IBKR_CLIENT_ID`.

```bash
# Gateway paper must be up on IBKR_PORT
python -m app.cli broker ping
python -m app.cli broker account
python -m app.cli broker positions
```

## Dependency

```bash
pip install -e ".[ibkr]"
# or base install — ib_async is in main dependencies
```

## Contract identity

IBKR’s unique instrument key is **`conId`**. The app:

- Reads `con_id` from Gateway `portfolio()` / `positions()`
- Persists it on `positions` and `position_lifecycles` (nullable; mock leaves null)
- Prefers `OrderRequest.con_id` on submit/close so Gateway does not re-qualify by symbol every time
- Keeps a process-local qualify cache (`app/brokers/ibkr_contracts.py`) shared by broker + market-data clients

`(symbol, venue)` remains the ops/book key for calendar, allowlists, and dual-book scheduling — not a substitute for `conId`.

## Notes

- First cutover is **US equities** via `SMART`/`USD`. Pass `OrderRequest.venue="AU"` (or set `PRIMARY_VENUE=AU`) so qualification prefers `SMART`/`AUD` (ASX primary). Direct `ASX` routing may require Gateway precautionary allow (error 10311). Dual-book scheduler: set `ENABLED_VENUES=US,AU` — see `docs/scheduler_and_leases.md`.
- What actually happened to the AU orders already recorded (contract identity, routing refusals, marketable-limit conversion, resting stops, fills) is read back by the read-only `GET /execution/au-order-path` — see `docs/au_order_path.md`.
- `clientId` must be unique per Gateway connection (avoid colliding with TWS UI tools).
- Outside RTH, IB may emit **Warning 399** (`ValidationError` → held until open). We map that to `accepted` / working, not rejected.
- Paper order smoke (far limit buy → open → cancel) was verified via `IbkrBroker` and `OrderManager`. Cancel resting test orders; do not leave far limits overnight.
