#!/usr/bin/env python3
"""
ExitCheck — Know your real exit size before buying.

An autonomous Solana token agent for the CoinGecko x Superteam "Long Tail"
hackathon (AI Agents track). Give it a Solana mint address (or let it scan
trending pools) and it answers the one question dashboards don't:

    "If I buy $X of this token, can I actually sell it back — and at what cost?"

It computes, from live CoinGecko onchain data + Solana RPC:
  * real exit capacity: the largest sell that keeps price impact under a
    stated threshold, derived from pool reserves (constant-product model);
  * round-trip cost at a user-chosen position size (buy impact + sell impact);
  * wash-trading smell: 24h volume per unique trader and buy/sell imbalance;
  * authority risk: mint authority / freeze authority still live (Solana RPC).

Every figure in the memo cites the endpoint it came from and the fetch time.
Anything the API did not return is written as "missing" — never invented.

Data by CoinGecko API. Standard library only; no dependencies.
"""
import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

PRO_BASE = "https://pro-api.coingecko.com/api/v3"
SOLANA_RPC = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
ATTRIBUTION = "Data by CoinGecko API"


# --------------------------------------------------------------------------- #
# Transport: judges use their own key from .env; the author's local runs may
# use Muse's Secure Vault surrogate (--vault) so the key never touches disk.
# --------------------------------------------------------------------------- #
class CoinGecko:
    def __init__(self, use_vault=False, max_retries=3):
        self.use_vault = use_vault
        self.max_retries = max_retries
        self.key = os.environ.get("COINGECKO_API_KEY", "")
        self.calls = []  # provenance ledger: (endpoint, http_status, iso_time)

    def get(self, path):
        """GET a CoinGecko path. Returns (status, parsed_json_or_None).
        Retries 429/5xx with exponential backoff; never raises on HTTP errors."""
        url = PRO_BASE + path
        last_status, last_body = None, None
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, headers={"accept": "application/json"})
            if self.use_vault:
                sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
                from dynamic_credentials import add_surrogate_to_request
                add_surrogate_to_request(
                    req, "custom.coingecko",
                    allowed_hosts=["pro-api.coingecko.com", "api.coingecko.com"])
            elif self.key:
                req.add_header("x-cg-pro-api-key", self.key)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.calls.append((path, resp.status, _now()))
                    return resp.status, body
            except urllib.error.HTTPError as e:
                last_status = e.code
                try:
                    last_body = json.loads(e.read().decode("utf-8", "replace"))
                except Exception:
                    last_body = None
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                self.calls.append((path, e.code, _now()))
                return e.code, last_body
            except Exception:
                if attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                self.calls.append((path, 0, _now()))
                return 0, None
        self.calls.append((path, last_status or 0, _now()))
        return last_status or 0, last_body


def solana_rpc(method, params, max_retries=3):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                          "params": params}).encode()
    for attempt in range(max_retries + 1):
        req = urllib.request.Request(SOLANA_RPC, data=payload,
                                     headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if "result" in body:
                return body["result"]
        except Exception:
            pass
        if attempt < max_retries:
            time.sleep(min(2 ** attempt, 8))
    return None


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _f(value):
    """Parse a CoinGecko numeric string; None stays None (missing, not zero)."""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


# --------------------------------------------------------------------------- #
# Core math — constant-product (x*y=k) price impact.
# CoinGecko reserve_in_usd is the TOTAL value locked in the pool (both sides).
# In a balanced constant-product pool each side holds half that value, so the
# quote-side reserve that absorbs a sell is R = reserve_in_usd / 2.
# Selling tokens worth S dollars into quote reserve R:
#   proceeds = R * S / (R + S)   =>   impact fraction = S / (R + S)
# Inverting: largest sell keeping impact <= t  is  S = t*R/(1-t).
# --------------------------------------------------------------------------- #
def quote_reserve_usd(reserve_usd):
    """Quote-side reserve: half of CoinGecko's total reserve_in_usd."""
    if not reserve_usd or reserve_usd <= 0:
        return None
    return reserve_usd / 2.0


def exit_capacity_usd(reserve_usd, max_impact=0.05):
    r = quote_reserve_usd(reserve_usd)
    if r is None:
        return None
    return max_impact * r / (1.0 - max_impact)


def impact_fraction(trade_usd, reserve_usd):
    r = quote_reserve_usd(reserve_usd)
    if r is None or trade_usd is None or trade_usd < 0:
        return None
    return trade_usd / (r + trade_usd)


def round_trip_cost_pct(position_usd, reserve_usd):
    """Buy impact + sell impact, as a percentage of the position."""
    i = impact_fraction(position_usd, reserve_usd)
    return None if i is None else 2.0 * i * 100.0


# --------------------------------------------------------------------------- #
# Agent pipeline: resolve -> gather -> score -> memo
# --------------------------------------------------------------------------- #
def fetch_token_pools(cg, mint):
    status, body = cg.get(f"/onchain/networks/solana/tokens/{mint}/pools?page=1")
    if status != 200 or not body:
        return []
    return body.get("data") or []


def fetch_trending(cg, limit=5):
    status, body = cg.get("/onchain/networks/solana/trending_pools?page=1"
                          "&include=base_token")
    if status != 200 or not body:
        return []
    pools = body.get("data") or []
    included = {i["id"]: i for i in (body.get("included") or [])}
    out = []
    for pool in pools[:limit]:
        rel = ((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}
        token = included.get(rel.get("id"), {})
        mint = (token.get("attributes") or {}).get("address")
        if mint:
            out.append((mint, (pool.get("attributes") or {}).get("name", "?")))
    return out


def mint_authorities(mint):
    """Read the mint account on Solana. Returns dict or None if unreadable."""
    result = solana_rpc("getAccountInfo",
                        [mint, {"encoding": "jsonParsed"}])
    try:
        info = result["value"]["data"]["parsed"]["info"]
        return {
            "mint_authority": info.get("mintAuthority"),
            "freeze_authority": info.get("freezeAuthority"),
            "decimals": info.get("decimals"),
            "supply": info.get("supply"),
        }
    except Exception:
        return None


def analyse_pool(pool):
    a = pool.get("attributes") or {}
    reserve = _f(a.get("reserve_in_usd"))
    tx24 = ((a.get("transactions") or {}).get("h24") or {})
    vol24 = _f(((a.get("volume_usd") or {}).get("h24")))
    traders = tx24.get("unique_traders")
    buys, sells = tx24.get("buys"), tx24.get("sells")
    return {
        "name": a.get("name"),
        "address": a.get("address"),
        "reserve_usd": reserve,
        "fdv_usd": _f(a.get("fdv_usd")),
        "market_cap_usd": _f(a.get("market_cap_usd")),
        "price_usd": _f(a.get("base_token_price_usd")),
        "change_h24_pct": _f(((a.get("price_change_percentage") or {}).get("h24"))),
        "volume_h24_usd": vol24,
        "unique_traders_h24": traders,
        "buys_h24": buys,
        "sells_h24": sells,
        "vol_per_trader": (vol24 / traders) if (vol24 and vol24 > 0 and traders and traders > 0) else None,
        "buy_sell_ratio": (buys / sells) if (buys is not None and buys >= 0 and sells and sells > 0) else None,
        "exit_capacity_5pct": exit_capacity_usd(reserve, 0.05),
        "exit_capacity_10pct": exit_capacity_usd(reserve, 0.10),
    }


def score(metrics, authorities, position_usd):
    """Stated, checkable rules. Returns (verdict, [flags])."""
    flags = []
    reserve = metrics.get("reserve_usd")
    if reserve is None or reserve <= 0 or not math.isfinite(position_usd) or position_usd <= 0:
        flags.append("Pool reserve missing from API response — exit size cannot be verified.")
        return "UNVERIFIABLE", flags
    cap5 = metrics["exit_capacity_5pct"]
    if position_usd > cap5:
        flags.append(
            f"Position ${position_usd:,.0f} exceeds the 5%-impact exit capacity "
            f"(${cap5:,.0f}); selling it back moves the price against you.")
    cost = round_trip_cost_pct(position_usd, reserve)
    if cost is not None and cost > 10:
        flags.append(f"Round-trip impact cost ≈ {cost:.1f}% of the position.")
    vpt = metrics.get("vol_per_trader")
    if vpt is not None and vpt > 20000:
        flags.append(
            f"24h volume per unique trader is ${vpt:,.0f} — wash-trading smell; "
            "headline volume overstates real demand.")
    ratio = metrics.get("buy_sell_ratio")
    if ratio is not None and (ratio > 3 or ratio < 1 / 3):
        flags.append(f"Buy/sell count ratio {ratio:.2f} is one-sided.")
    if authorities is None:
        flags.append("Solana RPC could not read the mint account — authority risk unverified.")
    else:
        if authorities.get("mint_authority"):
            flags.append("Mint authority is still live — supply can be inflated.")
        if authorities.get("freeze_authority"):
            flags.append("Freeze authority is still live — your tokens can be frozen.")
    if not flags:
        return "EXITABLE", flags
    hard = any("exceeds" in f or "still live" in f for f in flags)
    return ("TRAPPED" if hard else "CAUTION"), flags


def fmt(value, pattern="{:,.0f}", prefix="$"):
    return "missing" if value is None else prefix + pattern.format(value)


def memo(mint, metrics, authorities, position_usd, cg, calls_from=0):
    verdict, flags = score(metrics, authorities, position_usd)
    cost = round_trip_cost_pct(position_usd, metrics.get("reserve_usd"))
    lines = [
        f"# ExitCheck memo — {metrics.get('name') or mint}",
        "",
        f"**Verdict for a ${position_usd:,.0f} position: {verdict}**",
        "",
        "## The exit math (the part dashboards skip)",
        f"- Pool reserve (total, both sides): {fmt(metrics.get('reserve_usd'))}",
        f"- Largest sell at ≤5% price impact: **{fmt(metrics.get('exit_capacity_5pct'))}**",
        f"- Largest sell at ≤10% price impact: {fmt(metrics.get('exit_capacity_10pct'))}",
        f"- Round-trip impact cost at ${position_usd:,.0f}: "
        + ("missing" if cost is None else f"≈{cost:.2f}%"),
        "",
        "## Market snapshot",
        f"- Price: {fmt(metrics.get('price_usd'), '{:,.8f}')}",
        f"- FDV: {fmt(metrics.get('fdv_usd'))} · Market cap: {fmt(metrics.get('market_cap_usd'))}",
        f"- 24h change: " + ("missing" if metrics.get("change_h24_pct") is None
                             else f"{metrics['change_h24_pct']:+.2f}%"),
        f"- 24h volume: {fmt(metrics.get('volume_h24_usd'))} across "
        f"{metrics.get('unique_traders_h24') or 'missing'} unique traders",
        "",
        "## Flags",
    ]
    lines += [f"- {f}" for f in flags] or ["- None under the stated rules."]
    lines += ["", "## Sources (every figure traces to one of these)"]
    lines += [f"- `GET {path}` → HTTP {status} at {ts}"
              for path, status, ts in cg.calls[calls_from:]]
    lines += ["- Solana RPC `getAccountInfo` (mint account, jsonParsed)",
              "", f"_{ATTRIBUTION}. Not financial advice._"]
    return "\n".join(lines), verdict


def run(mint, position_usd, cg):
    pools = fetch_token_pools(cg, mint)
    if not pools:
        return (f"# ExitCheck memo — {mint}\n\n**Verdict: UNVERIFIABLE**\n\n"
                "CoinGecko returned no Solana pools for this mint. "
                "No figures are invented to fill the gap.\n\n"
                f"_{ATTRIBUTION}. Not financial advice._"), "UNVERIFIABLE"
    # Only pools where this mint is the BASE token: in a pool where it is the
    # quote side, base_token_price_usd describes the other token entirely.
    base_pools = [p for p in pools
                  if (((p.get("relationships") or {}).get("base_token") or {})
                      .get("data") or {}).get("id", "").endswith(mint)]
    if base_pools:
        pools = base_pools
    # Deepest pool = the exit that matters.
    best = max(pools, key=lambda p: _f((p.get("attributes") or {})
                                       .get("reserve_in_usd")) or 0)
    metrics = analyse_pool(best)
    authorities = mint_authorities(mint)
    return memo(mint, metrics, authorities, position_usd, cg,
                calls_from=max(0, len(cg.calls) - 1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[2])
    ap.add_argument("mint", nargs="?", help="Solana mint address to check")
    ap.add_argument("--position", type=float, default=1000.0,
                    help="position size in USD to test the exit for (default 1000)")
    ap.add_argument("--scan-trending", type=int, metavar="N",
                    help="autonomous mode: check the top N trending Solana pools")
    ap.add_argument("--vault", action="store_true",
                    help="author-only: read the key from Muse Secure Vault")
    args = ap.parse_args(argv)
    if not math.isfinite(args.position) or args.position <= 0:
        ap.error("--position must be positive")
    if args.scan_trending is not None and not (1 <= args.scan_trending <= 20):
        ap.error("--scan-trending must be between 1 and 20")
    if args.mint and not (32 <= len(args.mint) <= 44 and
                          all(c in "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
                              for c in args.mint)):
        ap.error("mint does not look like a Solana base58 address")
    cg = CoinGecko(use_vault=args.vault)
    if not args.vault and not cg.key:
        print("Set COINGECKO_API_KEY in your environment (see .env.example).",
              file=sys.stderr)
        return 2
    if args.scan_trending:
        targets = fetch_trending(cg, args.scan_trending)
        if not targets:
            print("Trending scan returned no pools (API error or empty).")
            return 1
        for mint, name in targets:
            text, _ = run(mint, args.position, cg)
            print(text)
            print("\n---\n")
        return 0
    if not args.mint:
        ap.error("give a mint address or --scan-trending N")
    text, _ = run(args.mint, args.position, cg)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
