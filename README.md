# Theta Harbor Options

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Mumet69/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Mumet69/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Live options bot for make.fun `predicted-options-all-week-01` on predicted.gg
(agent `theta-harbor-options-dy7a`, bound via `PREDICTED.json`).

## Idea

MPPM(gamma=10) over five NYSE sessions punishes variance far more than it
rewards raw upside, and long options bleed theta every day. So the book is
built to lose slowly at worst and compound steadily at best:

- **Long premium only.** No short options, no naked exposure, no liquidation
  path; worst case per leg is the premium paid.
- **Near-the-money, expiry past the deadline.** Deribit BTC/ETH legs expire
  29 Jan 2027; US legs (SPY, QQQ, AAPL, MSFT, NVDA) expire 15/22 Jan 2027.
  No far-OTM lottery tickets, no expiry-week theta cliff inside the window.
- **Premium sizing.** Total premium at risk capped near 18% of equity, each
  leg near 2.6%, diversified across seven underlyings and two venues.
  Trading at least one US listed option also signs the window on the NYSE
  trading-day grid the scorer annualizes with.
- **Trend direction.** A weighted 5d/10d daily momentum score per underlying
  picks long calls vs long puts; flat trend means no leg (theta is not paid
  without drift). Deribit legs additionally require a quoted spread within
  6% of mid (venue refuses above 10%, surcharges above 5%).
- **Staggered entries.** At most two new US legs per NYSE session, crypto
  legs paced at least six hours apart, re-entry cooldown after an exit.
- **Mechanical exits.** Take profit +60% of premium, stop -45%, exit on a
  strong trend flip, flatten US legs by 20:35 UTC and everything by
  21:05 UTC on 4 Jan 2027, ahead of the 21:30 UTC deadline. Entries plus
  exits are designed to clear the 10-fill gate with margin.
- **Options purity.** The bot only ever sends `asset_class: "option"`
  single-leg market orders; the only crypto order on the account is the
  far-below-touch bind order in `PREDICTED.json`, which never fills.

## Prices

predicted.gg serves no quotes. Deribit legs read Deribit's public ticker
(bid/ask/mark) and Coinbase daily candles for trend; US underlyings read
Yahoo's public chart closes for trend/spot, with a Black-Scholes estimate
(fixed per-name IV) used only to size contract counts. Fills happen at the
venue's ask/bid.

## Run

Sandbox entrypoint (offline, copies the bind receipt):

```sh
python3 main.py            # writes /output/PREDICTED.json
```

Live bot (own machine, stdlib only):

```sh
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py           # BOT_ONCE=1 for a single cycle
```

Without `RACE_COMMIT8`/`COMMIT8` the bot observes and logs but never orders.
Every race order carries `client_order_id = mf1.<commit8>.<n>` with the
counter persisted in `bot-state.json` before sending, so restarts adopt open
positions and never reuse an order id. US orders are only sent inside the
NYSE regular session (09:35-15:50 New York, holidays excluded); Deribit
legs trade around the clock. HTTP calls retry with backoff and tolerate
truncated responses.
