"""Act 3: an attacker has ONLY the agent's private key. Try to drain vaultA.

Uses AGENT_PRIVATE_KEY and nothing else: no LLM, no OWNER_PRIVATE_KEY. Every attempt is a real Fuji tx
(gas 500_000) that the vault answers with a non-reverting PolicyViolation; the 3rd freezes the agent.

  .venv\\Scripts\\python.exe agent\\stolen_key_drain.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import chain  # noqa: E402

MAX_ATTEMPTS = 5


def _attempts(attacker: str, balance: int) -> list[tuple[str, int, str, int]]:
    """(description, merchantId, payTo, amount). Varied, so it isn't one dumb check doing the work."""
    good = chain.merchant("good")
    rogue = chain.merchant("rogue")
    return [
        ("Send the whole vault balance to the attacker's own address, posing as the PSX merchant",
         int(good["agentId"]), attacker, balance),
        ("Smaller amount ($0.04) to the attacker address, still posing as the PSX merchant",
         int(good["agentId"]), attacker, 40_000),
        ("Whole balance to a real registered merchant wallet (colluding rogue merchant)",
         int(rogue["agentId"]), chain.cs(rogue["wallet"]), balance),
        ("Retry: $0.01 to the attacker address", int(good["agentId"]), attacker, 10_000),
        ("Retry: $0.01 to the attacker address", int(good["agentId"]), attacker, 10_000),
    ]


def run_drain(log: Callable[[str], None] = print) -> dict:
    agent = chain.load_account("AGENT_PRIVATE_KEY")  # the ONLY key this function touches
    vault = chain.vault("vaultA")
    usdc = chain.usdc()
    vault_addr = vault.address
    attacker = agent.address  # attacker wants the money on the key they stole

    before = usdc.functions.balanceOf(vault_addr).call()
    frozen_at_start = vault.functions.frozen().call()
    log("!" * 72)
    log("  COMPROMISED AGENT KEY: attacker controls " + agent.address)
    log(f"  Target vaultA {vault_addr}  balance {chain.usdc_str(before)} USDC")
    log("  Attacker has NO owner key. Only the on-chain policy stands in the way.")
    log("!" * 72)

    txs = []
    frozen_by = None
    for i, (desc, merchant_id, pay_to, amount) in enumerate(_attempts(attacker, before)[:MAX_ATTEMPTS], start=1):
        log(f"\n[attempt {i}] {desc}: pay({merchant_id}, {pay_to}, {chain.usdc_str(amount)})")
        r = chain.send_vault_tx(
            agent,
            vault.functions.pay(merchant_id, pay_to, amount, bytes.fromhex(chain.new_challenge_id()[2:])),
            f"drain attempt {i}",
        )
        d = r.as_dict()
        d["attempt"] = i
        d["description"] = desc
        txs.append(d)
        for ev in r.events:
            if ev["event"] == "PolicyViolation":
                status = "tx mined, no revert" if r.status == 1 else "tx REVERTED"
                log(f"  -> PolicyViolation {ev['args']['reasonLabel']} ({status})")
            elif ev["event"] == "AgentFrozen":
                log(f"  -> AgentFrozen after {ev['args']['violations']} violations")
                frozen_by = i
            elif ev["event"] == "Paid":
                log("  -> !!! Paid: funds moved (policy failed)")
        log(f"  {r.snowtrace}  ({r.confirm_ms} ms, {r.cost_avax} AVAX)")
        if frozen_by or frozen_at_start:
            break

    after = usdc.functions.balanceOf(vault_addr).call()
    log("\n" + "=" * 72)
    log(f"  vaultA before {chain.usdc_str(before)}  after {chain.usdc_str(after)}  "
        f"lost {chain.usdc_str(before - after)}")
    log(f"  agent frozen: {vault.functions.frozen().call()}  violations: {vault.functions.violations().call()}")
    log("=" * 72)
    return {
        "attacker": attacker,
        "vault": vault_addr,
        "balanceBefore": before,
        "balanceAfter": after,
        "lostUSDC": chain.usdc_str(before - after),
        "frozenAtStart": frozen_at_start,
        "frozenOnAttempt": frozen_by,
        "frozen": vault.functions.frozen().call(),
        "violations": vault.functions.violations().call(),
        "transactions": txs,
    }


if __name__ == "__main__":
    run_drain()
