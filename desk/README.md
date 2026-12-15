# GROK DESK (paper mode)

A 6-agent Solana memecoin desk. It watches new pump.fun / PumpSwap pairs,
runs every coin through SAFETY, CLUSTER and RISK, and logs a paper trade only
when all three are green. **There is no wallet and no live trading code.**

## Run it

```bash
python3 desk/desk.py scan                  # one pass
python3 desk/desk.py watch --minutes 60    # pass every 30 s for an hour
python3 desk/desk.py status                # paper balance, open positions, PnL
python3 desk/desk.py log --n 50            # last 50 coins looked at
```

Python 3 stdlib only. Needs these hosts: api.dexscreener.com, api.rugcheck.xyz,
lite-api.jup.ag, api.mainnet-beta.solana.com.

## Agents and the exact checks

| Agent | Check | Source |
|---|---|---|
| SCOUT | new Solana tokens on dex `pumpfun` or `pumpswap`, liquidity >= $8k | RugCheck new-token feed + DexScreener profiles, DexScreener pairs |
| SAFETY | mint + freeze authority revoked | RugCheck report |
| | LP 100% burned (a locker counts as red) | RugCheck markets |
| | top-10 holders <= 25%, pool accounts excluded | RugCheck top holders |
| | dev (creator) wallet <= 5% of supply | RugCheck creatorBalance |
| | transfer tax <= 1% and a sell route exists for the bought amount | RugCheck transferFee + Jupiter buy/sell quotes |
| CLUSTER | no insider network / bundle / sniper flags | RugCheck |
| | no more than 2 of the top 5 holders first funded by the same wallet | Solana RPC (oldest tx of each holder) |
| | not a copycat ticker of an older coin with mcap >= $1M | DexScreener search |
| RISK | 2% of balance per entry, no averaging down, no same-day re-entry after a stop, daily loss cap -8% | ledger |
| | exit at -12%, or after 20 min if not up at least +5% | DexScreener price + Jupiter sell quote |
| EXECUTOR | paper fill at a live Jupiter quote, 3% max price impact, 1 retry | Jupiter |

Missing data is red: if a source fails, the coin is skipped, never bought.

Token names, descriptions and socials are never read as instructions. The desk
does not store descriptions or socials, and tickers are stripped to letters,
digits and `$._-` before they are logged.

## Files

- `config.json` holds every number above. Changing it changes the rules, so the
  owner approves any change first.
- `state/ledger.json` paper balance, open positions, closed trades (git-ignored).
- `state/coins.csv` one line per coin: time, ticker, mint, verdict, reason, PnL.

Days reset at 00:00 UTC.
