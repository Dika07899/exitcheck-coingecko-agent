# ExitCheck — Know your real exit size before buying.

**ExitCheck is an autonomous Solana token agent that answers the one question
dashboards skip: "If I buy $X of this token, can I actually sell it back — and
at what cost?"** Built for the CoinGecko × Superteam **Long Tail** hackathon
(AI Agents track), 1–15 Dec 2026.

Every dashboard shows price, FDV and 24h volume. None of them tells a small
trader whether their position fits through the exit door. A token can show
$7.95M of daily volume while its deepest pool only absorbs an $8,894 sell before
price impact passes 5%. ExitCheck computes that number from live CoinGecko
onchain pool reserves, checks mint/freeze authority on Solana RPC, smells
wash trading from volume-per-unique-trader, and writes a memo in which
**every figure cites the endpoint it came from**. Anything the API did not
return is written as `missing` — never invented.

## Run it (60 seconds, no dependencies — Python 3.10+ standard library only)

```bash
git clone https://github.com/Dika07899/exitcheck-coingecko-agent && cd exitcheck-coingecko-agent
cp .env.example .env          # put your CoinGecko API key in .env
export $(grep -v '^#' .env | xargs)

# Check one token for a $1,000 position:
python3 src/exitcheck.py EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v --position 1000

# Autonomous mode — the agent scans trending Solana pools by itself:
python3 src/exitcheck.py --scan-trending 5 --position 1000

# Adversarial tests (rate limits, unknown tokens, empty data; no key needed):
python3 tests/test_exitcheck.py
```

## Example output (live, 12 Dec 2026)

From [`examples/live-scan-2026-12-12.md`](examples/live-scan-2026-12-12.md) —
the agent scanned trending Solana pools and reported, for a $1,000 position:

| Pool | Reserve | Largest sell ≤5% impact | Round-trip cost | Verdict |
|---|---|---|---|---|
| Punch / SOL | $337,966 | **$8,894** | ≈1.18% | EXITABLE |
| PENGUIN / SOL | $145,289 | **$3,823** | ≈2.72% | EXITABLE |
| BEAT / SOL | $64,414 | **$1,695** | ≈6.02% | EXITABLE |

Headline 24h volume on those pools was $7.95M / $0.51M / $5.89M. The exit
door is two to three orders of magnitude smaller than the volume headline —
that gap is the product.

![ExitCheck autonomous scan — Punch memo](assets/screenshot-1-scan-punch.png)
![ExitCheck autonomous scan — PENGUIN and BEAT memos](assets/screenshot-2-scan-penguin-beat.png)
![ExitCheck adversarial tests](assets/screenshot-3-tests.png)

## How it works

1. **Resolve** — a mint address directly, or autonomous trending-pool scan.
2. **Gather** — CoinGecko onchain pools for the token (deepest pool wins:
   that is the exit that matters) + Solana RPC `getAccountInfo` on the mint.
3. **Score** — stated, checkable rules (below), not vibes.
4. **Memo** — verdict first, exit math, flags, and a Sources ledger listing
   every API call with HTTP status and timestamp.

### The exit math

Constant-product pools (x·y=k): CoinGecko's `reserve_in_usd` is the pool's
total value locked (both sides), so the quote-side reserve that absorbs a
sell is *R* = `reserve_in_usd` / 2 for a balanced pool. Selling tokens worth
*S* dollars into quote reserve *R* yields proceeds `R·S/(R+S)`, so the price
impact fraction is `S/(R+S)`. Inverting gives the largest sell that keeps
impact under a threshold *t*: **`S = t·R/(1−t)`**. Round-trip cost at a
position size is buy impact + sell impact. Concentrated-liquidity pools
deviate from x·y=k; the memo states the model so anyone can disagree in
public.

### Scoring rules (verdicts)

- **TRAPPED** — position exceeds the 5%-impact exit capacity, or mint/freeze
  authority is still live.
- **CAUTION** — round-trip impact >10%, 24h volume per unique trader >$20,000
  (wash-trading smell), one-sided buy/sell ratio (>3 or <⅓), or authority
  risk could not be verified.
- **EXITABLE** — no flags under these rules.
- **UNVERIFIABLE** — CoinGecko returned no pools / no reserve. The agent says
  so instead of inventing numbers.

### Reliability

- 429/5xx from CoinGecko and Solana RPC are retried with exponential backoff.
- Unknown mints, empty `data`, and missing fields degrade to `missing` /
  UNVERIFIABLE — covered by `tests/test_exitcheck.py` (14 tests, no network).
- The API key is read from the environment only; it is never written to disk,
  logs, or the memo.

## How CoinGecko API is used

CoinGecko data is the product's core, not a decoration:

- `GET /api/v3/onchain/networks/solana/trending_pools` — autonomous scan mode.
- `GET /api/v3/onchain/networks/solana/tokens/{mint}/pools` — pool reserves,
  FDV, market cap, price, 24h volume, unique traders, buy/sell counts. The
  exit-capacity computation is impossible without `reserve_in_usd`.
- Analyst-plan access (hackathon) against `pro-api.coingecko.com` with the
  `x-cg-pro-api-key` header.

Data by CoinGecko API, attributed in every memo the agent writes.

## How Solana is used

- The agent works on Solana tokens and Solana DEX pools exclusively
  (CoinGecko onchain network `solana`).
- It reads the mint account directly from Solana mainnet RPC
  (`getAccountInfo`, jsonParsed) to verify mint authority, freeze authority,
  decimals and supply — including Token-2022 mints — as an independent second
  source next to CoinGecko.

## Roadmap

- Telegram/Discord alerts when a watched token's exit capacity drops below
  your position size.
- Holder-concentration and top-pool fragmentation checks via CoinGecko
  onchain token info.
- A pre-trade guard mode: block/warn before a swap whose size exceeds the
  exit door.

## License

MIT. Not financial advice.
