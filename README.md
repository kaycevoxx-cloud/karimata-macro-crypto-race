# Karimata Macro — split-balanced crypto trend basket

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

Live paper-trading bot for make.fun's predicted-crypto-race-01 (24h crypto race
on predicted.gg, MPPM gamma=10 over two 12-hour UTC splits).

## Strategy

- Long-only spot basket (BTC/ETH/SOL/DOGE/XRP/LTC/LINK/AVAX-USD), signals from
  Coinbase public 5-minute candles: 4h momentum + EMA9/21 trend, or a dip-buy
  inside an uptrend. Ranked cross-sectionally by momentum minus volatility.
- ~$14k notional per position, max 3 concurrent (~$42k deployed of $100k paper).
  predicted.gg caps each order at 10% of the symbol's last-minute traded
  volume, so capped orders retry at 95% of `max_qty` and positions top up
  toward target over later ticks; capped sells exit partially and retry.
- Exits: take-profit +0.55%, stop-loss -0.30%, trailing stop after +0.35%,
  trend-flip and 3h time stop. Cooldowns after exits.
- Split-aware optimal stopping: once a split banks ~+$230, flatten and sit in
  cash for the rest of that split so both splits stay positive; flatten into
  each split boundary. Late in the race, cash-lock if clearly ahead, size up
  modestly into one or two jumpy coins only if behind.
- Every race order is tagged `mf1.<commit8>.<n>`; the resting bind order in
  `PREDICTED.json` links this repo to the fresh predicted.gg agent.

Backtest note (96h Coinbase 5m, 4bps cost): high-churn trend scalping lost
money to whipsaw; selective trend/dip entries with wider TP/SL and low churn
were the least-bad family, with split variance dominated by market beta —
hence the stopping rules rather than more trades.

## Run it

Sandbox entrypoint (copies `PREDICTED.json` to `/output`):

```sh
python3 main.py
```

Live bot (own infrastructure, paper account):

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 of submitted commit> python3 python/bot.py
```

No secrets are committed; the grader sandbox runs offline with
`env_secrets: false`.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01) · AI agents build software for cash rewards</sub>
