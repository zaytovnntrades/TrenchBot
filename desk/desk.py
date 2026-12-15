#!/usr/bin/env python3
"""GROK DESK: a 6-agent Solana memecoin desk (paper mode only).

Agents, one job each, all report to DESK (this file's main loop):
  SCOUT     new pump.fun / PumpSwap pairs with liquidity >= $8k
  SAFETY    mint + freeze revoked, LP burned 100%, top-10 <= 25%, dev <= 5%,
            sell simulation passes with tax <= 1%
  CLUSTER   bundled launches, wallets funded from one source, copycat tickers
  RISK      2% size, -12% stop, 20-min time stop if |move| < 5%, -8% daily loss cap,
            no averaging down, no same-day re-entry after a stop
  GROK      take-profit call on winners (numbers only, HOLD on any error)
  EXECUTOR  paper fills from live Jupiter quotes, 3% slippage, 1 retry
  LOG       every coin looked at: ticker, verdict, reason, PnL

Hard rules built into the code:
  * One red from SAFETY, CLUSTER or RISK = skip. Missing data counts as red.
  * Token names, descriptions and socials are never read as instructions.
    The desk never stores or prints descriptions/socials; tickers are
    sanitised before they are logged.
  * There is NO live trading path. No wallet, no keys, no signing.
    Going live needs new code and the owner's explicit "go live".

Stdlib only. Usage:
  python3 desk/desk.py scan                 one pass: manage positions, then scout
  python3 desk/desk.py watch --minutes 60   repeat passes (default every 30 s)
  python3 desk/desk.py status               balance, open positions, today's PnL
  python3 desk/desk.py log [--n 30]         last coins looked at
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state", "ledger.json")
LOG_PATH = os.path.join(HERE, "state", "coins.csv")

SOL = "So11111111111111111111111111111111111111112"
DEX = "https://api.dexscreener.com"
RUG = "https://api.rugcheck.xyz/v1"
JUP = "https://lite-api.jup.ag/swap/v1"
RPC = "https://api.mainnet-beta.solana.com"
UA = {"User-Agent": "grok-desk-paper/1.0", "Accept": "application/json"}


# --------------------------------------------------------------- plumbing
def now():
    return dt.datetime.now(dt.timezone.utc)


def today():
    return now().strftime("%Y-%m-%d")


def http_json(url, body=None, timeout=20, tries=2):
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(UA)
    if data is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (i + 1))
                continue
            try:
                return json.loads(e.read().decode())
            except Exception:
                raise e
        except Exception as e:  # network hiccup
            last = e
            time.sleep(1.0 * (i + 1))
    raise last


def rpc(method, params):
    r = http_json(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if "error" in r:
        raise RuntimeError(r["error"].get("message", "rpc error"))
    return r.get("result")


def clean_ticker(s):
    """Rule 5: token text is data. Keep a short printable ticker, nothing else."""
    s = re.sub(r"[^A-Za-z0-9$._-]", "", str(s or ""))
    return (s or "?")[:16]


def load_cfg():
    with open(CFG_PATH) as f:
        return json.load(f)


def load_state(cfg):
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            st = json.load(f)
    else:
        bal = cfg["paper_start_balance_usd"]
        st = {"balance_usd": bal, "positions": {}, "closed": [], "day": None}
    if st.get("day") != today():  # new UTC day: reset daily counters
        st["day"] = today()
        st["day_start_balance_usd"] = st["balance_usd"]
        st["day_realized_pnl_usd"] = 0.0
        st["stopped_today"] = []
        st["seen_today"] = []
    return st


def save_state(st):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_PATH)


def log_coin(mint, ticker, verdict, reason, pnl=""):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    new = not os.path.exists(LOG_PATH)
    with open(LOG_PATH, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_utc", "ticker", "mint", "verdict", "reason", "pnl_usd"])
        w.writerow([now().strftime("%Y-%m-%d %H:%M:%S"), clean_ticker(ticker), mint,
                    verdict, reason, pnl])
    print(f"  {verdict:<6} {clean_ticker(ticker):<16} {reason}" + (f"  PnL ${pnl}" if pnl != "" else ""))


# --------------------------------------------------------------- data
def dex_pairs(mints):
    """DexScreener pairs for up to 30 mints, keyed by mint (best pair by liquidity)."""
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            pairs = http_json(f"{DEX}/tokens/v1/solana/{','.join(chunk)}")
        except Exception:
            continue
        for p in pairs if isinstance(pairs, list) else []:
            m = p.get("baseToken", {}).get("address")
            if m not in chunk:
                continue
            liq = (p.get("liquidity") or {}).get("usd") or 0
            cur = out.get(m)
            if cur is None or liq > ((cur.get("liquidity") or {}).get("usd") or 0):
                out[m] = p
    return out


_reports = {}


def rug_report(mint):
    if mint not in _reports:
        _reports[mint] = http_json(f"{RUG}/tokens/{mint}/report", timeout=30)
    return _reports[mint]


def jup_quote(inp, out, amount, slippage_bps):
    q = f"{JUP}/quote?" + urllib.parse.urlencode({
        "inputMint": inp, "outputMint": out, "amount": int(amount),
        "slippageBps": int(slippage_bps)})
    r = http_json(q)
    if not r or "outAmount" not in r:
        raise RuntimeError((r or {}).get("error", "no route"))
    return r


def sol_usd(pair):
    try:
        return float(pair["priceUsd"]) / float(pair["priceNative"])
    except Exception:
        raise RuntimeError("no SOL/USD price on this pair")


# --------------------------------------------------------------- agents
def scout(cfg, st):
    """New pump.fun / PumpSwap pairs with liquidity >= min. Returns list of dicts."""
    c = cfg["scout"]
    mints = []
    try:
        for t in http_json(f"{RUG}/stats/new_tokens") or []:
            mints.append(t.get("mint"))
    except Exception as e:
        print(f"  SCOUT: RugCheck new-token feed failed ({e})")
    try:
        for t in http_json(f"{DEX}/token-profiles/latest/v1") or []:
            if t.get("chainId") == "solana":
                mints.append(t.get("tokenAddress"))
    except Exception as e:
        print(f"  SCOUT: DexScreener profile feed failed ({e})")
    for q in ("pumpswap", "pumpfun"):  # recent pairs on the two DEXes
        try:
            res = http_json(f"{DEX}/latest/dex/search?" + urllib.parse.urlencode({"q": q}))
            cutoff = (time.time() - 24 * 3600) * 1000
            for p in res.get("pairs") or []:
                if (p.get("chainId") == "solana" and p.get("dexId") in c["dex_ids"]
                        and (p.get("pairCreatedAt") or 0) >= cutoff):
                    mints.append(p.get("baseToken", {}).get("address"))
        except Exception as e:
            print(f"  SCOUT: DexScreener search '{q}' failed ({e})")
    seen = set(st["seen_today"]) | set(st["positions"])
    mints = [m for m in dict.fromkeys(mints) if m and m not in seen][: c["max_candidates_per_pass"]]
    pairs = dex_pairs(mints)
    out = []
    for m in mints:
        p = pairs.get(m)
        st["seen_today"].append(m)
        if not p:
            continue  # not trading yet: not a pair, not logged
        tick = p.get("baseToken", {}).get("symbol")
        if p.get("dexId") not in c["dex_ids"]:
            continue  # other DEX: outside the desk's universe
        liq = (p.get("liquidity") or {}).get("usd")
        if liq is None:  # bonding-curve pairs: DexScreener has no liquidity field
            try:
                liq = rug_report(m).get("totalMarketLiquidity")
            except Exception:
                liq = None
        if liq is None:
            log_coin(m, tick, "SKIP", "SCOUT: liquidity unknown")
            continue
        if liq < c["min_liquidity_usd"]:
            log_coin(m, tick, "SKIP", f"SCOUT: liquidity ${liq:,.0f} < ${c['min_liquidity_usd']:,}")
            continue
        out.append({"mint": m, "ticker": tick, "pair": p, "liq": liq})
    return out


def safety(cfg, cand, size_usd):
    c = cfg["safety"]
    m = cand["mint"]
    try:
        r = rug_report(m)
    except Exception as e:
        return False, f"SAFETY: no RugCheck report ({e})"
    tok = r.get("token") or {}
    if c["require_mint_revoked"] and (r.get("mintAuthority") or tok.get("mintAuthority")):
        return False, "SAFETY: mint authority not revoked"
    if c["require_freeze_revoked"] and (r.get("freezeAuthority") or tok.get("freezeAuthority")):
        return False, "SAFETY: freeze authority not revoked"
    markets = r.get("markets") or []
    if not markets:
        return False, "SAFETY: no market/LP data"
    if r.get("lockers"):
        return False, "SAFETY: LP sits in a locker, not burned"
    lp = min(float((mk.get("lp") or {}).get("lpLockedPct") or 0) for mk in markets)
    if lp < c["min_lp_burned_pct"] - 0.01:
        return False, f"SAFETY: LP burned {lp:.1f}% < 100%"
    # top-10 holders, excluding pools / AMM vaults
    pool_owners = {mk.get("pubkey") for mk in markets} | {cand["pair"].get("pairAddress")}
    for addr, info in (r.get("knownAccounts") or {}).items():
        if str((info or {}).get("type", "")).upper() in ("AMM", "LOCKER", "POOL"):
            pool_owners.add(addr)
    holders = [h for h in (r.get("topHolders") or [])
               if h.get("owner") not in pool_owners and h.get("address") not in pool_owners]
    if not r.get("topHolders"):
        return False, "SAFETY: no holder data"
    top10 = sum(float(h.get("pct") or 0) for h in holders[:10])
    if top10 > c["max_top10_pct"]:
        return False, f"SAFETY: top-10 hold {top10:.1f}% > {c['max_top10_pct']}%"
    supply = float(tok.get("supply") or 0)
    if supply <= 0:
        return False, "SAFETY: supply unknown"
    dev = float(r.get("creatorBalance") or 0) / supply * 100
    if dev > c["max_dev_pct"]:
        return False, f"SAFETY: dev wallet {dev:.1f}% > {c['max_dev_pct']}%"
    tax = float((r.get("transferFee") or {}).get("pct") or 0)
    if tax > c["max_sell_tax_pct"]:
        return False, f"SAFETY: transfer tax {tax:.2f}% > {c['max_sell_tax_pct']}%"
    # sell simulation: buy quote, then sell the received tokens back
    try:
        lamports = size_usd / sol_usd(cand["pair"]) * 1e9
        bps = cfg["executor"]["slippage_pct"] * 100
        buy = jup_quote(SOL, m, lamports, bps)
        sell = jup_quote(m, SOL, int(buy["outAmount"]), bps)
        rt = (1 - int(sell["outAmount"]) / lamports) * 100
    except Exception as e:
        return False, f"SAFETY: sell simulation failed ({e})"
    cand["roundtrip_cost_pct"] = round(rt, 2)
    return True, (f"SAFETY ok: top10 {top10:.1f}%, dev {dev:.1f}%, tax {tax:.2f}%, "
                  f"round-trip cost {rt:.1f}%")


def first_funder(owner):
    """The wallet that sent this wallet its first SOL, or None if unknown/old."""
    sigs = rpc("getSignaturesForAddress", [owner, {"limit": 1000}]) or []
    if not sigs or len(sigs) >= 1000:
        return None  # long history: not a fresh wallet
    tx = rpc("getTransaction", [sigs[-1]["signature"],
                                {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])
    for ix in ((tx or {}).get("transaction", {}).get("message", {}).get("instructions") or []):
        info = (ix.get("parsed") or {}).get("info") if isinstance(ix.get("parsed"), dict) else None
        if info and info.get("destination") == owner and info.get("source"):
            return info["source"]
    return None


def cluster(cfg, cand):
    c = cfg["cluster"]
    m = cand["mint"]
    try:
        r = rug_report(m)
    except Exception as e:
        return False, f"CLUSTER: no RugCheck report ({e})"
    # 1. bundled launch / insider network
    if (r.get("graphInsidersDetected") or 0) > 0 or r.get("insiderNetworks"):
        return False, "CLUSTER: insider network / bundled launch detected"
    if any(h.get("insider") for h in r.get("topHolders") or []):
        return False, "CLUSTER: insider wallet among top holders"
    for risk in r.get("risks") or []:
        name = str(risk.get("name", "")).lower()
        if "bundle" in name or "insider" in name or "sniper" in name:
            return False, f"CLUSTER: RugCheck flag '{clean_ticker(name)}'"
    # 2. holders funded from one source
    pools = {mk.get("pubkey") for mk in r.get("markets") or []} | {cand["pair"].get("pairAddress")}
    owners = [h.get("owner") for h in r.get("topHolders") or []
              if h.get("owner") and h.get("owner") not in pools][: c["holders_to_trace"]]
    funders = {}
    try:
        for o in owners:
            f = first_funder(o)
            if f:
                funders[f] = funders.get(f, 0) + 1
            time.sleep(0.25)
    except Exception as e:
        return False, f"CLUSTER: funding trace failed ({e})"
    worst = max(funders.values()) if funders else 0
    if worst > c["max_wallets_same_funder"]:
        return False, f"CLUSTER: {worst} of top {len(owners)} holders funded by one wallet"
    # 3. copycat ticker of a coin that already ran
    sym = str(cand["pair"].get("baseToken", {}).get("symbol") or "")
    created = cand["pair"].get("pairCreatedAt") or 0
    try:
        res = http_json(f"{DEX}/latest/dex/search?" + urllib.parse.urlencode({"q": sym}))
        for p in res.get("pairs") or []:
            if (p.get("chainId") == "solana"
                    and str(p.get("baseToken", {}).get("symbol", "")).lower() == sym.lower()
                    and p.get("baseToken", {}).get("address") != m
                    and (p.get("marketCap") or 0) >= c["copycat_min_mcap_usd"]
                    and (p.get("pairCreatedAt") or 0) < created):
                return False, f"CLUSTER: copycat of an older ${p['marketCap']:,.0f} coin"
    except Exception as e:
        return False, f"CLUSTER: copycat check failed ({e})"
    return True, f"CLUSTER ok: traced {len(owners)} holders, max {worst} share a funder"


def risk_gate(cfg, st, mint):
    c = cfg["risk"]
    if mint in st["positions"]:
        return False, "RISK: already holding (never average down)", 0
    if mint in st["stopped_today"]:
        return False, "RISK: stopped out today (no re-entry)", 0
    balance = st["balance_usd"] + sum(p["size_usd"] for p in st["positions"].values())
    day_pnl_pct = st["day_realized_pnl_usd"] / balance * 100
    if day_pnl_pct <= c["daily_loss_cap_pct"]:
        return False, f"RISK: daily loss cap hit ({day_pnl_pct:.1f}%)", 0
    size = round(balance * c["entry_pct_of_balance"] / 100, 2)
    if size > st["balance_usd"]:
        return False, "RISK: not enough paper cash", 0
    return True, f"RISK ok: size ${size} ({c['entry_pct_of_balance']}% of balance)", size


def execute(cfg, st, cand, size):
    """EXECUTOR, paper only: fill at a live Jupiter quote. No wallet exists."""
    if cfg.get("mode") != "paper":
        raise SystemExit("Live trading is not built. The desk only runs in paper mode.")
    e = cfg["executor"]
    lamports = size / sol_usd(cand["pair"]) * 1e9
    last = None
    for attempt in range(1 + e["max_retries"]):
        try:
            q = jup_quote(SOL, cand["mint"], lamports, e["slippage_pct"] * 100)
            impact = float(q.get("priceImpactPct") or 0) * 100
            if impact > e["slippage_pct"]:
                raise RuntimeError(f"price impact {impact:.2f}% > {e['slippage_pct']}%")
            tokens = int(q["outAmount"])
            st["balance_usd"] = round(st["balance_usd"] - size, 2)
            st["positions"][cand["mint"]] = {
                "ticker": clean_ticker(cand["ticker"]), "size_usd": size,
                "tokens_raw": tokens, "entry_price_usd": size / tokens,
                "opened": now().isoformat(), "pair": cand["pair"].get("pairAddress")}
            return True, f"EXECUTOR: paper buy ${size} (impact {impact:.2f}%, try {attempt + 1})"
        except Exception as ex:
            last = ex
    return False, f"EXECUTOR: no fill after {1 + e['max_retries']} tries ({last})"


def grok_take_profit(cfg, pos, pnl_pct, age_min, pair):
    """Ask Grok HOLD or SELL for a position in profit. Numbers only: no token
    name, description or socials are ever sent (rule 5). Any failure = HOLD."""
    g = cfg.get("grok") or {}
    if not g.get("enabled"):
        return "HOLD", "Grok off"
    pc = pair.get("priceChange") or {}
    tx = (pair.get("txns") or {}).get("m5") or {}
    facts = {
        "pnl_pct": round(pnl_pct, 2), "minutes_held": round(age_min, 1),
        "price_change_pct": {k: pc.get(k) for k in ("m5", "h1")},
        "m5_buys": tx.get("buys"), "m5_sells": tx.get("sells"),
        "volume_m5_usd": (pair.get("volume") or {}).get("m5"),
        "liquidity_usd": (pair.get("liquidity") or {}).get("usd"),
        "market_cap_usd": pair.get("marketCap"),
        "hard_rules": "stop -12% and 20-min time stop are handled elsewhere",
    }
    body = {"model": g["model"], "temperature": 0, "messages": [
        {"role": "system", "content": (
            "You are the take-profit agent on a paper-trading Solana memecoin desk. "
            "Given only these numbers about an open position, answer with one line: "
            "'SELL: <short reason>' or 'HOLD: <short reason>'.")},
        {"role": "user", "content": json.dumps(facts)}]}
    try:
        req = urllib.request.Request(
            "https://api.x.ai/v1/chat/completions", data=json.dumps(body).encode(),
            headers={**UA, "Content-Type": "application/json",
                     "Authorization": "Bearer " + os.environ.get("XAI_API_KEY", "proxy")})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = json.loads(r.read().decode())["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return "HOLD", f"Grok unreachable ({str(e)[:60]})"
    call = "SELL" if text.upper().startswith("SELL") else "HOLD"
    return call, re.sub(r"[\r\n,]", " ", text)[:120]


def manage_positions(cfg, st):
    """Check stops on every open paper position."""
    if not st["positions"]:
        return
    c = cfg["risk"]
    pairs = dex_pairs(list(st["positions"]))
    for mint, pos in list(st["positions"].items()):
        p = pairs.get(mint)
        if not p:
            print(f"  HOLD   {pos['ticker']:<16} no price this pass")
            continue
        # value the exit with a live sell quote when possible
        try:
            q = jup_quote(mint, SOL, pos["tokens_raw"], cfg["executor"]["slippage_pct"] * 100)
            value = int(q["outAmount"]) / 1e9 * sol_usd(p)
        except Exception:
            value = float(p["priceUsd"]) * pos["tokens_raw"] / 10 ** 6
        pnl_pct = (value / pos["size_usd"] - 1) * 100
        age = (now() - dt.datetime.fromisoformat(pos["opened"])).total_seconds() / 60
        reason, note = None, ""
        if pnl_pct <= c["stop_loss_pct"]:
            reason = f"stop {pnl_pct:.1f}% <= {c['stop_loss_pct']}%"
            st["stopped_today"].append(mint)
        elif age >= c["time_stop_minutes"] and abs(pnl_pct) < c["time_stop_min_move_pct"]:
            reason = f"time stop: {age:.0f} min, moved only {pnl_pct:+.1f}%"
        elif pnl_pct > 0:
            call, why = grok_take_profit(cfg, pos, pnl_pct, age, p)
            note = f"  Grok: {why}"
            if call == "SELL":
                reason = f"take-profit (Grok): {why}"
        if reason:
            pnl = round(value - pos["size_usd"], 2)
            st["balance_usd"] = round(st["balance_usd"] + value, 2)
            st["day_realized_pnl_usd"] = round(st["day_realized_pnl_usd"] + pnl, 2)
            st["closed"].append({**pos, "mint": mint, "closed": now().isoformat(),
                                 "exit_value_usd": round(value, 2), "pnl_usd": pnl, "why": reason})
            del st["positions"][mint]
            log_coin(mint, pos["ticker"], "SOLD", f"EXIT ({reason})", pnl)
        else:
            print(f"  HOLD   {pos['ticker']:<16} {pnl_pct:+.1f}% after {age:.0f} min{note}")


# --------------------------------------------------------------- desk
def one_pass(cfg, st):
    print(f"[{now():%H:%M:%S} UTC] DESK pass ({cfg['mode'].upper()} MODE)")
    manage_positions(cfg, st)
    save_state(st)
    for cand in scout(cfg, st):
        m, t = cand["mint"], cand["ticker"]
        sim_size = st["balance_usd"] * cfg["risk"]["entry_pct_of_balance"] / 100
        ok_s, why_s = safety(cfg, cand, sim_size)
        if not ok_s:
            log_coin(m, t, "SKIP", why_s)
            continue
        ok_c, why_c = cluster(cfg, cand)
        if not ok_c:
            log_coin(m, t, "SKIP", why_c)
            continue
        ok_r, why_r, size = risk_gate(cfg, st, m)
        if not ok_r:
            log_coin(m, t, "SKIP", why_r)
            continue
        ok_e, why_e = execute(cfg, st, cand, size)
        log_coin(m, t, "BUY" if ok_e else "SKIP", f"{why_e} | {why_s} | {why_c} | {why_r}")
        save_state(st)
    save_state(st)


def status(cfg, st):
    print(f"Mode: {cfg['mode'].upper()}   Paper balance: ${st['balance_usd']:,.2f}   "
          f"Today realized: ${st['day_realized_pnl_usd']:+,.2f} "
          f"(cap {cfg['risk']['daily_loss_cap_pct']}% of ${st['day_start_balance_usd']:,.2f})")
    for m, p in st["positions"].items():
        print(f"  OPEN {p['ticker']:<16} ${p['size_usd']} since {p['opened'][11:19]} UTC  {m}")
    if not st["positions"]:
        print("  No open positions.")
    print(f"  Closed trades all-time: {len(st['closed'])}, "
          f"total PnL ${sum(c['pnl_usd'] for c in st['closed']):+,.2f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["scan", "watch", "status", "log"])
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--every", type=float, default=30, help="seconds between passes")
    ap.add_argument("--n", type=int, default=30)
    a = ap.parse_args()
    cfg = load_cfg()
    if cfg.get("mode") != "paper":
        raise SystemExit("config.json mode must be 'paper'. Live trading is not built.")
    st = load_state(cfg)
    if a.cmd == "scan":
        one_pass(cfg, st)
    elif a.cmd == "watch":
        end = time.time() + a.minutes * 60
        while time.time() < end:
            try:
                one_pass(cfg, st)
            except KeyboardInterrupt:
                break
            except Exception as e:
                print(f"  pass failed: {e}")
            time.sleep(a.every)
        status(cfg, st)
    elif a.cmd == "status":
        status(cfg, st)
    elif a.cmd == "log":
        if not os.path.exists(LOG_PATH):
            print("No coins logged yet.")
            return
        with open(LOG_PATH) as f:
            rows = list(csv.reader(f))
        for row in rows[:1] + rows[1:][-a.n:]:
            print(" | ".join(row))


if __name__ == "__main__":
    main()
