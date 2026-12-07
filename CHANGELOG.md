# Bridge changelog

## 0.10.0 — 2026-12-07

- **Lot limits and prices for the position size calculator.** For each instrument it syncs, the
  Bridge now also sends the broker's lot step, minimum and maximum lot and the latest bid/ask the
  terminal holds (with its time). When an instrument's profit currency differs from the account
  currency, the Bridge also sends the currency pair that converts it (for example GBPUSD for an
  EURGBP trade on a USD account), if the broker lists one. Values the terminal cannot give exactly
  are left out, never sent as 0.
- **Broker server clock.** About once an hour the Bridge compares the time of live ticks of
  symbols that are already in your Market Watch with Tanrenway's own time and sends the broker's
  UTC offset with the next batch. Trade times of accounts synced only by the Bridge are then shown
  in UTC across daylight-saving changes, as for web-synced accounts. Your PC clock does not affect
  the result (it is corrected against Tanrenway's time), and the Bridge never adds symbols to your
  Market Watch.
- Needs a Tanrenway server that accepts these optional fields (K61 or later); older Bridge
  versions keep working without them.

## 0.9.0

- If Tanrenway cannot accept a piece of trade data, the Bridge keeps it on your PC, shows a note on
  the account and continues syncing everything else. Shorter, clearer messages. After updating,
  an older Bridge version cannot open your account data any more.
