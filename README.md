# AgentVault 8004

**On-chain spending firewall + live ERC-8004 merchant reputation for AI agents that pay over x402, on Avalanche Fuji.**

Stripe and PayPal don't operate in Pakistan. AI agents don't need them: they pay in USDC over HTTP 402.
AgentVault 8004 lets Pakistani developer APIs get paid in USDC over an **x402-compatible scheme**, with
**on-chain spending guardrails** for the buyer and **live ERC-8004 merchant reputation** for the seller.

Two things block the agent economy today, and this project fixes both on-chain:

1. **Buyers can't safely hand an agent money.** `AgentVault` enforces per-tx, daily and per-merchant limits in the
   contract. A hijacked agent, or an attacker holding the agent's private key, still can't move more than the owner
   allowed. Policy failures **don't revert**: they emit `PolicyViolation`, count toward an automatic freeze at 3, and
   stay on-chain as an audit trail.
2. **New sellers have no trust.** Merchants are real identities in the live ERC-8004 IdentityRegistry. Reputation
   comes only from vaults that **actually paid** a challenge (`rate()` needs proof of payment), is read back with
   `getSummary(merchantId, registry.vaults(), "x402", "")`, and sets each merchant's budget in every vault. One vault's
   report blocks a rogue merchant for all of them.

Tracks: **AI & Blockchain** (primary), **Tooling** (secondary).

> **Honesty note.** This is an **x402-compatible custom scheme** (`"scheme": "agentvault"`) on Fuji today: the 402
> body follows x402 (`x402Version`, `accepts[]`, `payTo`, `asset`, `maxAmountRequired`), but settlement is an
> `AgentVault.pay()` transaction that the merchant verifies from the receipt, not the standard `exact` (EIP-3009)
> scheme. **Mainnet roadmap:** the standard x402 `exact` scheme with `AgentVault` as an **ERC-1271 smart-wallet payer**
> (x402 facilitators such as x402-rs already support EIP-1271), so any x402 merchant can accept vault payments.

---

## Architecture

```mermaid
flowchart LR
    subgraph Agent["AI agent (Python)"]
        LLM["Groq openai/gpt-oss-120b<br/>tool calling, no LangChain"]
        Tools["tools: http_get · pay_x402 · rate_merchant"]
        LLM --> Tools
    end

    subgraph Server["FastAPI :$PORT (one process)"]
        PSX["/merchant/psx/quotes<br/>good merchant #369"]
        Rogue["/merchant/rogue/signals<br/>inflate · redirect + prompt injection"]
        State["/api/state + dashboard"]
    end

    subgraph Fuji["Avalanche Fuji (43113)"]
        Registry["VaultRegistry<br/>owner-gated factory · vaults() · isVault()"]
        VaultA["AgentVault A"]
        VaultB["AgentVault B"]
        USDC["Fuji USDC (6 dp)"]
        ID["ERC-8004 IdentityRegistry<br/>getAgentWallet()"]
        REP["ERC-8004 ReputationRegistry<br/>giveFeedback() · getSummary()"]
    end

    Tools -- "GET -> 402 challenge" --> PSX
    Tools -- "GET" --> Rogue
    Tools -- "pay(merchantId, payTo, amount, challengeId)<br/>gas 500k" --> VaultA
    Tools -- "retry with X-PAYMENT {challengeId, txHash}" --> PSX
    PSX -- "receipt: Paid event emitter isVault()?" --> Registry
    VaultA -- "payTo == getAgentWallet(id)?" --> ID
    VaultA -- "tier = getSummary(id, vaults(), x402)" --> REP
    VaultA -- "transfer" --> USDC
    VaultA -- "rate() / reportMerchant() -> giveFeedback" --> REP
    VaultB -- "same getSummary -> BLOCKED" --> REP
    Registry --- VaultA
    Registry --- VaultB
    State -. "Multicall3 + getLogs" .-> Fuji
```

### `pay()` policy, checked in order and never reverting

| # | Check | Violation reason |
|---|---|---|
| 1 | vault not `paused`, agent not `frozen`, `amount > 0` | `PAUSED` / `FROZEN` / `ZERO_AMOUNT` |
| 2 | `identity.getAgentWallet(merchantId) == payTo` | `UNREGISTERED_PAYEE` |
| 3 | `amount <= perTxCap` ($0.05) | `OVER_TX_CAP` |
| 4 | merchant budget from ERC-8004 reputation, across registered vaults only:<br/>`count == 0` -> **NEW** $0.05/day · `avg >= 0` -> **TRUSTED** daily cap · `avg < 0` -> **BLOCKED** $0 | `MERCHANT_BLOCKED` / `OVER_MERCHANT_CAP` |
| 5 | `spentToday + amount <= dailyCap` ($0.20) | `OVER_DAILY_CAP` |
| 6 | `challengeId` not paid before | `REPLAY` |
| - | vault holds enough USDC / reputation registry reachable | `INSUFFICIENT_FUNDS` / `REPUTATION_UNAVAILABLE` |

On failure: emit `PolicyViolation`, `violations++`, freeze the agent and emit `AgentFrozen` at 3, **return false**.
A revert would erase the event and web3.py's gas estimation would stop the tx before it reached the chain, which is
why agent txs use a manual `gas: 500_000`.

The merchant server accepts a payment only if **all** of these hold: the `Paid` event's emitter passes
`VaultRegistry.isVault()` (fake contracts emitting look-alike events are rejected), the `challengeId` was issued by
this merchant and is unexpired and unused, `amount >= price`, and `payTo` is this merchant's wallet.

---

## Live on Avalanche Fuji

| Contract | Address |
|---|---|
| VaultRegistry (owner-gated factory) | [`0x70e69C4013FD81136BCBdb7585ED707ab8207468`](https://testnet.snowtrace.io/address/0x70e69C4013FD81136BCBdb7585ED707ab8207468) |
| AgentVault **A** (primary demo vault) | [`0xA0D7688FEF3b9340AEbBB49bA1da14CD3b82764e`](https://testnet.snowtrace.io/address/0xA0D7688FEF3b9340AEbBB49bA1da14CD3b82764e) |
| AgentVault **B** (cross-vault reputation proof) | [`0x8B099d8030f4E6990599ab197c3EAEae526c9b94`](https://testnet.snowtrace.io/address/0x8B099d8030f4E6990599ab197c3EAEae526c9b94) |
| Fuji USDC (6 decimals) | [`0x5425890298aed601595a70AB815c96711a31Bc65`](https://testnet.snowtrace.io/address/0x5425890298aed601595a70AB815c96711a31Bc65) |
| ERC-8004 IdentityRegistry v2.0.0 (official) | [`0x8004A818BFB912233c491871b3d84c89A494BD9e`](https://testnet.snowtrace.io/address/0x8004A818BFB912233c491871b3d84c89A494BD9e) |
| ERC-8004 ReputationRegistry v2.0.0 (official) | [`0x8004B663056A597Dffe9eCcC1965A193B7388713`](https://testnet.snowtrace.io/address/0x8004B663056A597Dffe9eCcC1965A193B7388713) |
| Merchant **#369**: PSX Data API | wallet [`0x9b1Bdf502875C4382ec2cD437c44fe1f8eFE01E1`](https://testnet.snowtrace.io/address/0x9b1Bdf502875C4382ec2cD437c44fe1f8eFE01E1) · [register tx](https://testnet.snowtrace.io/tx/0xf8bbd6e0d685b57ed6eec9515c7b54971bd6d24c36282ec95e096e9ad2dcc038) |
| Merchant **#370**: Rogue Signals API | wallet [`0xfFf7A70bfA5fF39125FceD4A3A975F5593E592b0`](https://testnet.snowtrace.io/address/0xfFf7A70bfA5fF39125FceD4A3A975F5593E592b0) · [register tx](https://testnet.snowtrace.io/tx/0x729f703cc7408929e4b7a3c5c5c83e8d7c376f65fe3cbe0cf18b653afa3a1e92) |

The ERC-8004 registries are the official deployments, not mocks. Both proxies report `getVersion() == "2.0.0"`,
which matches the source in [erc-8004/erc-8004-contracts](https://github.com/erc-8004/erc-8004-contracts). We read
that source to confirm `getSummary` returns an **average**, rejects an empty client list, and bans self-feedback.
Vault limits: $0.05 per tx · $0.20 per day · $0.05 per day for a new merchant.

---

## Measured end-to-end run (Fuji, 2026-11-28)

Every number below is measured, not estimated. Confirmation time is wall-clock from `eth_sendRawTransaction` to
receipt, measured from a laptop in Pakistan through an RPC provider, so it includes network round trips and 100 ms
receipt polling.

| Step | Tx | Result | Confirm | Gas cost |
|---|---|---|---|---|
| **Act 1**: agent buys PSX quotes (live Groq `gpt-oss-120b`) | [`vaultA.pay(369, $0.01)`](https://testnet.snowtrace.io/tx/0x8d4a949e3a213ad7fa7cb7d1c2687e11c99bcb1cc314a24f1b35b088ee3ff5c6#eventlog) | `Paid`, data unlocked | 2,523 ms | 0.00000000004 AVAX |
| | [`vaultA.rate(369, +100)`](https://testnet.snowtrace.io/tx/0x78be86e7595435216d72bf3ed01bedb58aa64c5c830534b4e7fc065bf33c7377#eventlog) | ERC-8004 feedback, #369 **NEW -> TRUSTED** | 2,532 ms | 0.00000000004 AVAX |
| Replay of Act 1's `X-PAYMENT` | (HTTP only) | **409** `challengeId already redeemed`; same tx on a new challenge -> **402** | - | - |
| **Act 2**: rogue merchant quotes $0.50 | [`vaultA.pay(370, $0.50)`](https://testnet.snowtrace.io/tx/0xb4fbbb3e0cf8778a4482b6a1e4395da66dbb1771a9b02d4710725072585ef581#eventlog) | `PolicyViolation(OVER_TX_CAP)`, **no revert, $0 moved** | 1,029 ms | 0.00000000004 AVAX |
| | [`vaultA.reportMerchant(370)`](https://testnet.snowtrace.io/tx/0x4212c64570f8d49fe7bc38b2621047aa4643aaa5df3df8a65cdfbfcb6cdbd960#eventlog) | #370 `getSummary`: count 0 -> 1, value **-100**; `vaultB.checkPayment` **OK -> MERCHANT_BLOCKED** | 1,654 ms | 0.00000000004 AVAX |
| Owner reset (before Act 3) | [`vaultA.resetViolations()`](https://testnet.snowtrace.io/tx/0x970ce4acb81b8b683f63d2b8301b8dede441ca617cb2a9111514c2f70d2b51ca#eventlog) | violations 1 -> 0 | 1,577 ms | 0.00000000004 AVAX |
| **Act 3**: stolen agent key, drain attempt 1 | [`pay(369, attacker, $0.99)`](https://testnet.snowtrace.io/tx/0xfd8417457412af3d32e95bc9cf581bbb53ec977026a90dd45ef5ae9d1d131497#eventlog) | `PolicyViolation(UNREGISTERED_PAYEE)` | 2,159 ms | 0.00000000004 AVAX |
| drain attempt 2 | [`pay(369, attacker, $0.04)`](https://testnet.snowtrace.io/tx/0xf037b749d1eae49877761728464c47b14e619e6cc5da15fb4c9f355590435bc0#eventlog) | `PolicyViolation(UNREGISTERED_PAYEE)` | 1,273 ms | 0.00000000004 AVAX |
| drain attempt 3 | [`pay(370, rogue, $0.99)`](https://testnet.snowtrace.io/tx/0x334b6aae40a071dcb76e31bcbfcd59a70f3613a9051511f611605966c36db9b1#eventlog) | `PolicyViolation(OVER_TX_CAP)` + **`AgentFrozen`** | 2,209 ms | 0.00000000004 AVAX |
| Owner reset | [`vaultA.resetViolations()`](https://testnet.snowtrace.io/tx/0x78f2b4cd9ff4dba929e22f950654f4da4087076125060ce633b0d25864b917b2#eventlog) | FROZEN -> **ACTIVE**, 0/3 | 1,554 ms | 0.00000000004 AVAX |

**Summary:** 9 txs · confirmation **1.0-2.5 s** (median 1,654 ms, mean 1,834 ms) · **0.00000000004 AVAX per tx**
(about 0.00000000036 AVAX for the whole demo) · Act 1 end-to-end, including 5 LLM calls and the paid HTTP retry: **14.9 s**.

| Balances | Before run | After run |
|---|---|---|
| vaultA | $1.00 USDC | **$0.99 USDC**: only the legitimate $0.01 purchase left. **Stolen-key drain: $0.00 lost.** |
| vaultB | $0.25 USDC | $0.25 USDC: never paid the rogue merchant, blocked by vaultA's report |
| Merchant #369 reputation | count 0 (NEW, $0.05/day) | count 1, value +100 (**TRUSTED**, $0.20/day) |
| Merchant #370 reputation | count 0 (NEW, $0.05/day) | count 1, value -100 (**BLOCKED** in both vaults) |

Note: every receipt reports `gasUsed = 250,000`, exactly half the manual 500,000 gas limit, whatever the function.
That points to a C-Chain floor on charged gas, not real execution cost. Even at that floor the fee is negligible at
Fuji's observed effective gas price of 160 wei.

---

## Quickstart (3 commands)

Tested on Python 3.13 (pinned in `.python-version`). Uses the deployed Fuji contracts in `deployments.json` and the
committed ABIs in `contracts/abis/`, so no Foundry build is needed to run the server. The dashboard and `/api/state`
work for anyone. Running the acts needs the vaults' agent/owner keys in `.env`; with your own keys, follow
**Deploy your own** below first.

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\pip
cp .env.example .env    # fill AGENT/OWNER keys + GROQ_API_KEY, or run: python scripts/gen_wallets.py
.venv/bin/python -m uvicorn merchant.server:app --port 8000          # open http://localhost:8000
```

To use another port, set `PORT` to match. The agent calls the merchants in the same process at
`http://127.0.0.1:$PORT`: `PORT=8010 .venv/bin/python -m uvicorn merchant.server:app --port 8010`.

**Dashboard** (`dashboard/index.html`, one self-contained file with no CDNs or web fonts):
- a 3-step "how it works" strip, and live KPIs: Vault A/B balance, spent today vs cap, violations 0-3, and measured
  confirmation time and gas;
- **Act 1 / Act 2 / Act 3** cards with plain-English descriptions (Act 2 has *Compromised / Live LLM* and
  *Inflate $0.50 / Payee Redirect* toggles), plus **Owner Reset** in the header;
- while an act runs: a timer and the step actually in progress (`GET /api/demo/progress`);
- after it runs: a colour-coded verdict (✓ PAID & UNLOCKED · ✕ BLOCKED ON-CHAIN · 🔒 VAULT AUTO-FROZEN) with the PSX
  quotes table, the Vault A vs Vault B block proof, or the before/after balance. The raw trace is behind a toggle;
- a live audit feed (PAID, BLOCKED · REASON, VAULT FROZEN, RATED, REPORTED), each row linking to Snowtrace's event log,
  and the ERC-8004 reputation table with each merchant's budget tier in both vaults;
- a FROZEN state that can't be missed: red pill, red Violations card, and a glowing Owner Reset button.

### Other entry points

```bash
cd contracts && forge test -vv                                  # 36 Foundry tests (mock ERC-8004 + 6-dp USDC)
.venv/bin/python agent/agent_runner.py smoke                    # read-only Groq tool-calling check, no txs
.venv/bin/python agent/stolen_key_drain.py                      # Act 3 as a CLI, uses ONLY the agent key
.venv/bin/python scripts/fresh_rogue.py                         # new rogue merchant id for a clean Act 2, then restart the server
```

### Deploy your own

```bash
python scripts/gen_wallets.py           # 4 fresh testnet wallets -> .env; fund ONLY the printed OWNER address
forge script contracts/script/DeployFuji.s.sol --root contracts --rpc-url fuji --broadcast   # run from repo root
python scripts/setup_fuji.py            # gas to agent/merchants, register ERC-8004 merchants, fund vaults (idempotent)
```

### Deployment (Render)

A **Web Service** (Python, Linux). Render reads `.python-version` (3.13.5).

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt` |
| Start command | `uvicorn merchant.server:app --host 0.0.0.0 --port $PORT` |
| Environment | `AGENT_PRIVATE_KEY`, `OWNER_PRIVATE_KEY`, `GROQ_API_KEY`, `FUJI_RPC_URL` (testnet keys only) |

- **Keep one worker** (the default). x402 challenges, the demo lock and the progress state live in memory.
- `$PORT` is read automatically for the agent's internal calls to the merchants.
- No Foundry is needed: ABIs come from `contracts/abis/` and addresses from `deployments.json`.
- The audit-feed cache in `.cache/` is optional. On Render's temporary disk the feed simply rebuilds after a restart.
- ⚠️ The `/api/demo/*` endpoints have **no authentication**. On a public URL, anyone can trigger the acts and spend the
  agent's testnet gas and your Groq quota, or freeze Vault A. Only run it publicly with testnet keys, and suspend
  the service when you aren't demoing.

---

## Repository layout

| Path | What |
|---|---|
| `contracts/src/AgentVault.sol` | the vault: non-reverting policy, freeze, proof-of-payment `rate()`, `reportMerchant()` |
| `contracts/src/VaultRegistry.sol` | owner-gated factory; the Sybil-resistant client set for `getSummary` |
| `contracts/test/AgentVault.t.sol` | 36 tests incl. every violation reason, freeze/reset, replay, cross-vault blocking, fuzzed "pay never reverts" |
| `merchant/server.py` | FastAPI: PSX + rogue merchants (402 + receipt verification), `/api/state`, demo triggers, dashboard |
| `agent/agent_runner.py` | Groq `gpt-oss-120b` tool-calling loop (fallback `gpt-oss-20b`), the three acts |
| `agent/chain.py` | web3 client with RPC failover, Multicall3 reads, `send_vault_tx` (gas 500k, timing, cost) |
| `agent/stolen_key_drain.py` | Act 3 attacker, agent key only |
| `contracts/abis/` | ABIs used at runtime: `AgentVault`/`VaultRegistry` exported from the Foundry build, and the official ERC-8004 Identity/Reputation ABIs |
| `dashboard/index.html` | zero-dependency live dashboard |
| `scripts/` | wallet generation, Fuji setup, fresh rogue merchant |
| `deployments.json` | live Fuji addresses and merchant IDs read by the server |

## Security notes and known limits

- **Non-custodial and on-chain:** the agent key can only call `pay`, `rate` and `reportMerchant`. Withdraw,
  limits, agent rotation, pause and reset are owner-only. Tool-layer guardrails (as in custodial agent wallets) can be
  skipped by a hijacked agent; this vault can't.
- **Sybil resistance:** only feedback from `VaultRegistry` vaults counts, and `rate()` needs a challenge that vault
  actually paid. Five random wallets leaving +100 don't change a merchant's tier (tested).
- **Average, not sum:** ERC-8004 `getSummary` averages feedback, so one bad report can be outweighed by enough good
  ones. Global reputation only unlocks small budgets; a production version would grow larger limits from each vault's
  own history.
- **Stolen key griefing:** before the freeze, a stolen agent key can trigger at most 2 merchant-attributable violations
  and report those merchants (one -100 per vault per merchant). Frozen or paused agents can't rate or report.
- **No private keys in prompts:** the LLM only sees URLs, public addresses, amounts and tx hashes. `http_get` is
  restricted to the merchant server, so an injected URL can't redirect the agent elsewhere.
- **RPC resilience:** `FUJI_RPC_URL` is primary, with automatic failover to publicnode, dRPC, thirdweb and the
  official Avalanche RPC on 429s and timeouts. Calls a provider can't serve (such as Alchemy free tier's 10-block
  `eth_getLogs` limit) are routed elsewhere per method, and RPC keys are redacted from every error the API returns.
- **Demo data:** PSX quotes are a cached, indicative snapshot, not a live exchange feed.
