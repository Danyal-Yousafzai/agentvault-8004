"""Idempotent Fuji setup after DeployFuji.s.sol has been broadcast.

  A. distribute gas  OWNER -> AGENT, GOOD_MERCHANT, ROGUE_MERCHANT (0.06 AVAX each, skip if >= 0.04)
  B. register both merchants in the live ERC-8004 IdentityRegistry from their own wallets
  C. fund vaultA to $1.00 and vaultB to $0.25 USDC from OWNER
  D. write merchants + Snowtrace links into deployments.json

Safe to re-run: every step checks on-chain state first and skips what is already done.

Usage:  .venv\\Scripts\\python.exe scripts\\setup_fuji.py
"""

from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv
from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import Web3
from web3.logs import DISCARD
from web3.middleware import ExtraDataToPOAMiddleware

ROOT = Path(__file__).resolve().parent.parent
DEPLOYMENTS = ROOT / "deployments.json"
FORGE_OUTPUT = ROOT / "contracts" / "deployments" / "fuji.json"  # written by DeployFuji.s.sol --broadcast
IDENTITY_ABI_PATH = ROOT / "contracts" / "abis" / "IdentityRegistry.json"

CHAIN_ID = 43113
SNOWTRACE = "https://testnet.snowtrace.io"
USDC_ADDRESS = "0x5425890298aed601595a70AB815c96711a31Bc65"
IDENTITY_ADDRESS = "0x8004A818BFB912233c491871b3d84c89A494BD9e"
REPUTATION_ADDRESS = "0x8004B663056A597Dffe9eCcC1965A193B7388713"

# thresholds for a fresh setup
MIN_OWNER_AVAX = Web3.to_wei(Decimal("0.40"), "ether")
MIN_OWNER_USDC = 1_500_000  # $1.50 (6 decimals)
GAS_TOPUP = Web3.to_wei(Decimal("0.06"), "ether")
# must stay below GAS_TOPUP, or every re-run would top the same wallets up again
GAS_SKIP_IF_ABOVE = Web3.to_wei(Decimal("0.04"), "ether")
OWNER_GAS_BUFFER = Web3.to_wei(Decimal("0.05"), "ether")  # for approve/deposit txs

VAULT_TARGETS = {"vaultA": 1_000_000, "vaultB": 250_000}  # $1.00, $0.25
MERCHANTS = {
    "good": ("GOOD_MERCHANT_PRIVATE_KEY", "https://agentvault.local/merchants/psx.json"),
    "rogue": ("ROGUE_MERCHANT_PRIVATE_KEY", "https://agentvault.local/merchants/rogue.json"),
}

FAUCETS = (
    "  Fuji AVAX: https://core.app/tools/testnet-faucet/?subnet=c&token=c  (or https://faucet.avax.network/)\n"
    "  Fuji USDC: https://faucet.circle.com/  (Avalanche Fuji)"
)

ERC20_ABI = [
    {"type": "function", "name": "balanceOf", "stateMutability": "view",
     "inputs": [{"name": "a", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "allowance", "stateMutability": "view",
     "inputs": [{"name": "o", "type": "address"}, {"name": "s", "type": "address"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "approve", "stateMutability": "nonpayable",
     "inputs": [{"name": "s", "type": "address"}, {"name": "v", "type": "uint256"}],
     "outputs": [{"name": "", "type": "bool"}]},
]
VAULT_ABI = [
    {"type": "function", "name": "deposit", "stateMutability": "nonpayable",
     "inputs": [{"name": "amount", "type": "uint256"}], "outputs": []},
    {"type": "function", "name": "owner", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "agent", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
]
REGISTRY_ABI = [
    {"type": "function", "name": "isVault", "stateMutability": "view",
     "inputs": [{"name": "v", "type": "address"}], "outputs": [{"name": "", "type": "bool"}]},
]


# ----------------------------------------------------------------------------- helpers

def fmt_avax(wei: int) -> str:
    return f"{Decimal(wei) / Decimal(10**18):.4f} AVAX"


def fmt_usdc(units: int) -> str:
    return f"${Decimal(units) / Decimal(10**6):.2f} USDC"


def tx_url(h) -> str:
    return f"{SNOWTRACE}/tx/{Web3.to_hex(h)}"


def addr_url(a: str) -> str:
    return f"{SNOWTRACE}/address/{a}"


def die(msg: str) -> None:
    print(msg)
    sys.exit(1)


def load_account(var: str) -> LocalAccount:
    pk = os.getenv(var)
    if not pk:
        die(f"{var} missing from .env. Run scripts/gen_wallets.py first.")
    return Account.from_key(pk)


def load_deployments() -> dict:
    """Root deployments.json, overlaid with the latest forge deploy output (contracts/deployments/fuji.json).

    Merchant IDs live in the shared ERC-8004 registry, independent of our vaults, so they survive a redeploy.
    """
    dep = json.loads(DEPLOYMENTS.read_text(encoding="utf-8")) if DEPLOYMENTS.exists() else {}
    if FORGE_OUTPUT.exists():
        dep.update(json.loads(FORGE_OUTPUT.read_text(encoding="utf-8")))
    if "vaultRegistry" not in dep:
        die("No deployment found. Broadcast the deploy first (from the repo root):\n"
            "  forge script contracts/script/DeployFuji.s.sol --root contracts --rpc-url fuji --broadcast")
    return dep


def save_deployments(d: dict) -> None:
    DEPLOYMENTS.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")


def fees(w3: Web3) -> dict:
    base = w3.eth.get_block("latest")["baseFeePerGas"]
    tip = w3.eth.max_priority_fee
    return {"maxFeePerGas": base * 2 + tip, "maxPriorityFeePerGas": tip}


def send(w3: Web3, acct: LocalAccount, tx: dict, label: str):
    """Sign + send + wait. Gas is estimated (+30%) unless the caller sets it."""
    tx = {
        "from": acct.address,
        "chainId": CHAIN_ID,
        "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
        **fees(w3),
        **tx,
    }
    if "gas" not in tx:
        tx["gas"] = int(w3.eth.estimate_gas(tx) * 1.3)
    signed = acct.sign_transaction(tx)
    h = w3.eth.send_raw_transaction(signed.raw_transaction)
    rcpt = w3.eth.wait_for_transaction_receipt(h, timeout=120)
    if rcpt["status"] != 1:
        die(f"  x {label} FAILED: {tx_url(h)}")
    print(f"  + {label}: {tx_url(h)}")
    return rcpt


# ----------------------------------------------------------------------------- steps

def step_a_gas(w3: Web3, owner: LocalAccount, others: dict[str, str], usdc, usdc_needed: int) -> None:
    print("\n[A] Gas distribution")
    to_fund = {name: a for name, a in others.items() if w3.eth.get_balance(a) < GAS_SKIP_IF_ABOVE}
    avax = w3.eth.get_balance(owner.address)
    usdc_bal = usdc.functions.balanceOf(owner.address).call()
    print(f"  OWNER {owner.address}: {fmt_avax(avax)}, {fmt_usdc(usdc_bal)}")

    fresh = len(to_fund) == len(others) and usdc_needed == sum(VAULT_TARGETS.values())
    if fresh:
        need_avax, need_usdc = MIN_OWNER_AVAX, MIN_OWNER_USDC
    else:  # partial re-run: only require what is still outstanding
        need_avax = GAS_TOPUP * len(to_fund) + (OWNER_GAS_BUFFER if usdc_needed else 0)
        need_usdc = usdc_needed
    if avax < need_avax or usdc_bal < need_usdc:
        print(f"\n  OWNER is underfunded. Has {fmt_avax(avax)} / needs {fmt_avax(need_avax)}; "
              f"has {fmt_usdc(usdc_bal)} / needs {fmt_usdc(need_usdc)}.")
        print(f"  Fund {owner.address}:\n{FAUCETS}")
        sys.exit(0)

    for name, a in others.items():
        if name not in to_fund:
            print(f"  = {name} already has {fmt_avax(w3.eth.get_balance(a))}, skipping")
            continue
        send(w3, owner, {"to": a, "value": GAS_TOPUP, "gas": 21_000}, f"{fmt_avax(GAS_TOPUP)} -> {name} {a}")


def step_b_register(w3: Web3, identity, dep: dict) -> None:
    print("\n[B] ERC-8004 merchant registration (live IdentityRegistry)")
    merchants = dep.setdefault("merchants", {})
    register = identity.get_function_by_signature("register(string)")
    for key, (pk_var, uri) in MERCHANTS.items():
        acct = load_account(pk_var)
        existing = merchants.get(key, {})
        if "agentId" in existing:
            wallet = identity.functions.getAgentWallet(int(existing["agentId"])).call()
            if wallet.lower() == acct.address.lower():
                print(f"  = {key}: agentId {existing['agentId']} already registered to {acct.address}, skipping")
                continue
            print(f"  ! {key}: stored agentId {existing['agentId']} maps to {wallet}, re-registering")

        rcpt = send(w3, acct, register(uri).build_transaction({"from": acct.address}), f"register {key} ({uri})")
        events = [e for e in identity.events.Registered().process_receipt(rcpt, errors=DISCARD)
                  if e["args"]["owner"].lower() == acct.address.lower()]
        if len(events) != 1:
            die(f"  x could not find Registered event for {key} in {tx_url(rcpt['transactionHash'])}")
        agent_id = int(events[0]["args"]["agentId"])

        wallet = identity.functions.getAgentWallet(agent_id).call()
        if wallet.lower() != acct.address.lower():
            die(f"  x getAgentWallet({agent_id}) = {wallet}, expected {acct.address}")
        print(f"    {key}: agentId {agent_id}, getAgentWallet OK ({wallet})")
        merchants[key] = {
            "agentId": agent_id,
            "wallet": acct.address,
            "agentURI": uri,
            "registerTx": tx_url(rcpt["transactionHash"]),
        }
        save_deployments(dep)  # persist progress immediately


def step_c_fund(w3: Web3, owner: LocalAccount, usdc, dep: dict) -> None:
    print("\n[C] Vault funding")
    for key, target in VAULT_TARGETS.items():
        vault_addr = Web3.to_checksum_address(dep[key])
        bal = usdc.functions.balanceOf(vault_addr).call()
        if bal >= target:
            print(f"  = {key} holds {fmt_usdc(bal)} (>= {fmt_usdc(target)}), skipping")
            continue
        amount = target - bal
        vault = w3.eth.contract(address=vault_addr, abi=VAULT_ABI)
        if usdc.functions.allowance(owner.address, vault_addr).call() < amount:
            send(w3, owner, usdc.functions.approve(vault_addr, amount).build_transaction({"from": owner.address}),
                 f"approve {fmt_usdc(amount)} for {key}")
        send(w3, owner, vault.functions.deposit(amount).build_transaction({"from": owner.address}),
             f"deposit {fmt_usdc(amount)} into {key}")
        print(f"    {key} now holds {fmt_usdc(usdc.functions.balanceOf(vault_addr).call())}")


def step_d_write(w3: Web3, dep: dict, owner: LocalAccount, others: dict[str, str], usdc) -> None:
    print("\n[D] deployments.json")
    dep["wallets"] = {"owner": owner.address, **{k.lower(): v for k, v in others.items()}}
    dep["balances"] = {
        k: fmt_usdc(usdc.functions.balanceOf(Web3.to_checksum_address(dep[k])).call()) for k in VAULT_TARGETS
    }
    dep["snowtrace"] = {
        "vaultRegistry": addr_url(dep["vaultRegistry"]),
        "vaultA": addr_url(dep["vaultA"]),
        "vaultB": addr_url(dep["vaultB"]),
        "identityRegistry": addr_url(IDENTITY_ADDRESS),
        "reputationRegistry": addr_url(REPUTATION_ADDRESS),
        "usdc": addr_url(USDC_ADDRESS),
        **{f"{k}Merchant": addr_url(m["wallet"]) for k, m in dep.get("merchants", {}).items()},
    }
    save_deployments(dep)
    print(f"  + wrote {DEPLOYMENTS}")
    print(json.dumps(dep, indent=2))


# ----------------------------------------------------------------------------- main

def main() -> None:
    load_dotenv(ROOT / ".env")
    rpc = os.getenv("FUJI_RPC_URL", "https://api.avax-test.network/ext/bc/C/rpc")
    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 30}))
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    if not w3.is_connected() or w3.eth.chain_id != CHAIN_ID:
        die(f"Not connected to Avalanche Fuji via {rpc}")

    owner = load_account("OWNER_PRIVATE_KEY")
    others = {
        "AGENT": load_account("AGENT_PRIVATE_KEY").address,
        "GOOD_MERCHANT": load_account("GOOD_MERCHANT_PRIVATE_KEY").address,
        "ROGUE_MERCHANT": load_account("ROGUE_MERCHANT_PRIVATE_KEY").address,
    }

    dep = load_deployments()
    for k in ("vaultRegistry", "vaultA", "vaultB"):
        if k not in dep or not w3.eth.get_code(Web3.to_checksum_address(dep[k])):
            die(f"deployments.json: {k} missing or has no code on Fuji. Re-run the deploy.")
    registry = w3.eth.contract(address=Web3.to_checksum_address(dep["vaultRegistry"]), abi=REGISTRY_ABI)
    for k in VAULT_TARGETS:
        if not registry.functions.isVault(Web3.to_checksum_address(dep[k])).call():
            die(f"{k} is not registered in VaultRegistry {dep['vaultRegistry']}")
        v = w3.eth.contract(address=Web3.to_checksum_address(dep[k]), abi=VAULT_ABI)
        if v.functions.owner().call() != owner.address or v.functions.agent().call() != others["AGENT"]:
            die(f"{k} owner/agent don't match .env. Was it deployed with these keys?")

    usdc = w3.eth.contract(address=USDC_ADDRESS, abi=ERC20_ABI)
    identity_abi = json.loads(IDENTITY_ABI_PATH.read_text(encoding="utf-8"))
    identity_abi = identity_abi["abi"] if isinstance(identity_abi, dict) else identity_abi
    identity = w3.eth.contract(address=IDENTITY_ADDRESS, abi=identity_abi)

    usdc_needed = sum(
        max(0, t - usdc.functions.balanceOf(Web3.to_checksum_address(dep[k])).call())
        for k, t in VAULT_TARGETS.items()
    )

    step_a_gas(w3, owner, others, usdc, usdc_needed)
    step_b_register(w3, identity, dep)
    step_c_fund(w3, owner, usdc, dep)
    step_d_write(w3, dep, owner, others, usdc)
    print("\nSetup complete.")


if __name__ == "__main__":
    main()
