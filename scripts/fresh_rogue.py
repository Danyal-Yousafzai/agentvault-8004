"""Register a FRESH rogue merchant identity on the live ERC-8004 IdentityRegistry (Fuji) for a clean Act 2.

Why: AgentVault.reportMerchant() is once per merchant per vault, so after a rehearsal merchant #370 is already
reported (and already BLOCKED everywhere). A new agentId starts at count 0 / NEW tier, so the stage shows the
full "0 -> -100 -> blocked in vaultB" drop again.

Registers from ROGUE_MERCHANT_PRIVATE_KEY (so getAgentWallet(newId) == rogue wallet, no EIP-712 needed),
then updates deployments.json -> merchants.rogue and keeps the old ids in merchants.rogueHistory.

  .venv\\Scripts\\python.exe scripts\\fresh_rogue.py
  then RESTART the server (it caches deployments.json at startup)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from web3.logs import DISCARD  # noqa: E402

from agent import chain  # noqa: E402

DEPLOYMENTS = ROOT / "deployments.json"
AGENT_URI = "https://agentvault.local/merchants/rogue.json"


def main() -> int:
    w3 = chain.w3()
    if w3.eth.chain_id != chain.CHAIN_ID:
        print("not connected to Avalanche Fuji")
        return 1
    rogue = chain.load_account("ROGUE_MERCHANT_PRIVATE_KEY")
    dep = json.loads(DEPLOYMENTS.read_text(encoding="utf-8"))
    old = dep.get("merchants", {}).get("rogue", {})
    print(f"rogue wallet {rogue.address}, current rogue agentId {old.get('agentId')}")

    bal = w3.eth.get_balance(rogue.address)
    if bal == 0:
        print("rogue wallet has no AVAX for gas; run scripts/setup_fuji.py first")
        return 1

    identity = chain.identity()
    fn = identity.get_function_by_signature("register(string)")(AGENT_URI)
    block = w3.eth.get_block("latest")
    tip = w3.eth.max_priority_fee
    tx = fn.build_transaction({
        "from": rogue.address,
        "chainId": chain.CHAIN_ID,
        "nonce": w3.eth.get_transaction_count(rogue.address, "pending"),
        "maxFeePerGas": block["baseFeePerGas"] * 2 + tip,
        "maxPriorityFeePerGas": tip,
    })
    tx["gas"] = int(tx["gas"] * 1.3)
    t0 = time.perf_counter()
    h = w3.eth.send_raw_transaction(rogue.sign_transaction(tx).raw_transaction)
    rcpt = w3.eth.wait_for_transaction_receipt(h, timeout=120, poll_latency=0.2)
    ms = int((time.perf_counter() - t0) * 1000)
    if rcpt["status"] != 1:
        print(f"register reverted: {chain.tx_url(h)}")
        return 1

    events = [e for e in identity.events.Registered().process_receipt(rcpt, errors=DISCARD)
              if e["args"]["owner"].lower() == rogue.address.lower()]
    if len(events) != 1:
        print(f"no Registered event for the rogue wallet in {chain.tx_url(h)}")
        return 1
    new_id = int(events[0]["args"]["agentId"])
    wallet = identity.functions.getAgentWallet(new_id).call()
    if wallet.lower() != rogue.address.lower():
        print(f"getAgentWallet({new_id}) = {wallet}, expected {rogue.address}")
        return 1

    merchants = dep.setdefault("merchants", {})
    if old.get("agentId") is not None:
        merchants.setdefault("rogueHistory", []).append(old)
    merchants["rogue"] = {
        "agentId": new_id,
        "wallet": rogue.address,
        "agentURI": AGENT_URI,
        "registerTx": chain.tx_url(h),
    }
    dep.setdefault("snowtrace", {})["rogueMerchant"] = chain.addr_url(rogue.address)
    DEPLOYMENTS.write_text(json.dumps(dep, indent=2) + "\n", encoding="utf-8")

    print(f"registered fresh rogue merchant agentId {new_id} in {ms} ms: {chain.tx_url(h)}")
    print(f"getAgentWallet({new_id}) == {wallet}  (verified)")
    print("deployments.json updated. Restart the server so it picks up the new id.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
