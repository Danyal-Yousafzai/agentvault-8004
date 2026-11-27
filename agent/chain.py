"""Shared Fuji plumbing: web3 client, ABIs, deployments, and the one function that sends AgentVault txs.

Rules enforced here:
  - every AgentVault tx (pay / rate / reportMerchant / owner calls) uses an explicit gas limit of 500_000
  - private keys are only ever turned into LocalAccount objects; nothing in this module returns or logs them
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlparse
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import Web3
from web3.logs import DISCARD
from web3.middleware import ExtraDataToPOAMiddleware
from web3.providers import JSONBaseProvider

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

CHAIN_ID = 43113
SNOWTRACE = "https://testnet.snowtrace.io"
VAULT_GAS_LIMIT = 500_000  # manual gas: no estimation, and getSummary inside pay() never runs out of gas
USDC_DECIMALS = 6
DEMO_PRICE = 10_000  # $0.01

REASONS = {
    1: "PAUSED",
    2: "FROZEN",
    3: "ZERO_AMOUNT",
    4: "UNREGISTERED_PAYEE",
    5: "OVER_TX_CAP",
    6: "MERCHANT_BLOCKED",
    7: "OVER_MERCHANT_CAP",
    8: "OVER_DAILY_CAP",
    9: "REPLAY",
    10: "INSUFFICIENT_FUNDS",
    11: "REPUTATION_UNAVAILABLE",
}
TIERS = {0: "UNAVAILABLE", 1: "NEW", 2: "TRUSTED", 3: "BLOCKED"}

ERC20_ABI = [
    {"type": "function", "name": "balanceOf", "stateMutability": "view",
     "inputs": [{"name": "a", "type": "address"}], "outputs": [{"name": "", "type": "uint256"}]},
]


def reason_label(code: int) -> str:
    return REASONS.get(int(code), f"UNKNOWN_{code}")


def tx_url(h) -> str:
    return f"{SNOWTRACE}/tx/{Web3.to_hex(h)}"


def addr_url(a: str) -> str:
    return f"{SNOWTRACE}/address/{a}"


def usdc_str(units: int) -> str:
    return f"${Decimal(int(units)) / Decimal(10**USDC_DECIMALS):.2f}"


def new_challenge_id() -> str:
    return "0x" + secrets.token_hex(32)


# ----------------------------------------------------------------------------- ABIs / deployments

def _load_abi(path: Path) -> list:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["abi"] if isinstance(data, dict) else data


ABI_DIR = ROOT / "contracts" / "abis"  # committed: deploys need no Foundry build
FORGE_OUT = ROOT / "contracts" / "out"  # gitignored build output, used only as a fallback


def abi_path(name: str) -> Path:
    """contracts/abis/<name>.json first; then the Foundry artifact contracts/out/<name>.sol/<name>.json."""
    for p in (ABI_DIR / f"{name}.json", FORGE_OUT / f"{name}.sol" / f"{name}.json"):
        if p.exists():
            return p
    raise FileNotFoundError(f"ABI for {name} not found in {ABI_DIR} or {FORGE_OUT}")


@lru_cache
def abis() -> dict[str, list]:
    # AgentVault/VaultRegistry: exported from our Foundry build. Identity/Reputation: official erc-8004 repo ABIs.
    return {name: _load_abi(abi_path(name))
            for name in ("AgentVault", "VaultRegistry", "IdentityRegistry", "ReputationRegistry")}


VAULT_EVENT_NAMES = ("Paid", "PolicyViolation", "AgentFrozen", "Rated", "MerchantReported", "ViolationsReset", "PausedSet")


@lru_cache
def deployments() -> dict:
    return json.loads((ROOT / "deployments.json").read_text(encoding="utf-8"))


# ----------------------------------------------------------------------------- web3

PUBLIC_FUJI_RPC = "https://api.avax-test.network/ext/bc/C/rpc"
BACKUP_RPCS = [
    "https://avalanche-fuji-c-chain-rpc.publicnode.com",
    "https://avalanche-fuji.drpc.org",
    "https://43113.rpc.thirdweb.com",
    PUBLIC_FUJI_RPC,
]


def rpc_label(url: str) -> str:
    """Host only. Dedicated RPC URLs carry an API key in the path; never show or log it."""
    return urlparse(url).netloc or "rpc"


def redact(text: str) -> str:
    """Replace every configured RPC URL (with its key) by its bare host."""
    for url in sorted(set(rpc_urls()), key=len, reverse=True):
        text = text.replace(url, rpc_label(url))
        text = text.replace(url.rstrip("/"), rpc_label(url))
    return text


def rpc_urls() -> list[str]:
    primary = os.getenv("FUJI_RPC_URL", "").strip() or PUBLIC_FUJI_RPC
    return [primary] + [u for u in BACKUP_RPCS if u.rstrip("/") != primary.rstrip("/")]


class RpcUnavailable(RuntimeError):
    pass


class FailoverProvider(JSONBaseProvider):
    """Primary FUJI_RPC_URL first; on 429 / timeout / connection error / JSON-RPC rate-limit error, puts that
    endpoint on cooldown and tries the next one. One attempt per endpoint, so failover is fast."""

    COOLDOWN_S = 60.0
    METHOD_SKIP_S = 600.0
    RATE_LIMIT_HINTS = ("rate limit", "too many requests", "capacity", "throughput")
    # endpoint can't serve THIS call (e.g. Alchemy free tier: eth_getLogs max 10 blocks) -> route the method elsewhere
    METHOD_LIMIT_HINTS = ("block range", "range too large", "free tier", "up to a", "not supported", "not available")

    def __init__(self, urls: list[str], timeout: float = 20.0) -> None:
        super().__init__()
        self.urls = urls
        self.providers = [
            Web3.HTTPProvider(u, request_kwargs={"timeout": timeout}, exception_retry_configuration=None) for u in urls
        ]
        self.cooldown_until = [0.0] * len(urls)
        self.method_skip: dict[tuple[int, str], float] = {}
        self.active = 0
        self.logs_via: int | None = None
        self._lock = threading.Lock()
        self.failovers: deque[dict] = deque(maxlen=20)

    def _order(self, method: str) -> list[int]:
        now = time.time()
        idx = range(len(self.urls))
        ok = [i for i in idx if self.cooldown_until[i] <= now and self.method_skip.get((i, method), 0) <= now]
        rest = sorted((i for i in idx if i not in ok),
                      key=lambda i: max(self.cooldown_until[i], self.method_skip.get((i, method), 0)))
        return ok + rest  # still try cooling/skipped endpoints as a last resort

    def _log(self, i: int, kind: str, why: str) -> None:
        self.failovers.append({"at": int(time.time()), "endpoint": rpc_label(self.urls[i]), "kind": kind,
                               "error": redact(why)[:160]})

    def _fail(self, i: int, why: str) -> None:
        """Whole endpoint unhealthy (429, timeout, connection, 5xx)."""
        with self._lock:
            self.cooldown_until[i] = time.time() + self.COOLDOWN_S
            self._log(i, "cooldown", why)

    def _skip_method(self, i: int, method: str, why: str) -> None:
        """Endpoint is fine but refuses this call shape; keep using it for everything else."""
        with self._lock:
            self.method_skip[(i, method)] = time.time() + self.METHOD_SKIP_S
            self._log(i, f"skip {method}", why)

    def _is_method_limit(self, err: Any) -> bool:
        msg = str(err.get("message", "") if isinstance(err, dict) else err).lower()
        return any(h in msg for h in self.METHOD_LIMIT_HINTS)

    def _is_rate_limited(self, err: Any) -> bool:
        if not isinstance(err, dict):
            return False
        msg = str(err.get("message", "")).lower()
        return err.get("code") in (429, -32005) or any(h in msg for h in self.RATE_LIMIT_HINTS)

    def make_request(self, method, params):
        last: Exception | None = None
        for i in self._order(method):
            try:
                resp = self.providers[i].make_request(method, params)
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                body = e.response.text[:300] if e.response is not None else ""
                if status in (400, 404, 405, 413) and status != 429:
                    self._skip_method(i, method, f"HTTP {status}: {body}")
                else:
                    self._fail(i, f"HTTP {status}: {body or e}")
                last = e
                continue
            except (requests.Timeout, requests.ConnectionError) as e:
                self._fail(i, f"{type(e).__name__}: {e}")
                last = e
                continue
            err = resp.get("error") if isinstance(resp, dict) else None
            if err and self._is_rate_limited(err):
                self._fail(i, f"JSON-RPC {err.get('code')}: {err.get('message')}")
                last = RpcUnavailable(str(err.get("message")))
                continue
            if err and self._is_method_limit(err):
                self._skip_method(i, method, f"JSON-RPC {err.get('code')}: {err.get('message')}")
                last = RpcUnavailable(str(err.get("message")))
                continue
            if err and method == "eth_sendRawTransaction" and "already known" in str(err.get("message", "")).lower():
                # a previous endpoint accepted it before failing over; same signed tx -> same hash
                resp = {"jsonrpc": "2.0", "id": resp.get("id"), "result": Web3.to_hex(Web3.keccak(hexstr=params[0]))}
            if method == "eth_getLogs":
                self.logs_via = i
            else:
                self.active = i
            return resp
        raise RpcUnavailable(redact(f"all Fuji RPC endpoints failed; last error: {last}"))

    def is_connected(self, show_traceback: bool = False) -> bool:
        return any(p.is_connected() for p in self.providers)

    def status(self) -> dict:
        now = time.time()
        return {
            "active": rpc_label(self.urls[self.active]),
            "primary": rpc_label(self.urls[0]),
            "onPrimary": self.active == 0,
            "getLogsVia": rpc_label(self.urls[self.logs_via]) if self.logs_via is not None else None,
            "coolingDown": [rpc_label(u) for u, t in zip(self.urls, self.cooldown_until) if t > now],
            "methodSkips": sorted({f"{rpc_label(self.urls[i])}:{m}" for (i, m), t in self.method_skip.items() if t > now}),
            "recentFailovers": list(self.failovers)[-5:],
        }


def rpc_status() -> dict:
    return w3().provider.status()


@lru_cache
def w3() -> Web3:
    """Fuji client with endpoint failover.

    Drops the 'validation' middleware, which otherwise sends eth_chainId before EVERY eth_call.
    """
    client = Web3(FailoverProvider(rpc_urls()))
    client.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    try:
        client.middleware_onion.remove("validation")
    except (ValueError, KeyError):
        pass
    return client


MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"  # canonical address, same on every EVM chain
_MULTICALL3_ABI = [{
    "type": "function", "name": "aggregate3", "stateMutability": "payable",
    "inputs": [{"name": "calls", "type": "tuple[]", "components": [
        {"name": "target", "type": "address"}, {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}]}],
    "outputs": [{"name": "returnData", "type": "tuple[]", "components": [
        {"name": "success", "type": "bool"}, {"name": "returnData", "type": "bytes"}]}],
}]


@lru_cache
def _has_multicall() -> bool:
    return len(w3().eth.get_code(MULTICALL3)) > 0


def _abi_type(o: dict) -> str:
    if o["type"].startswith("tuple"):
        return "(" + ",".join(_abi_type(c) for c in o["components"]) + ")" + o["type"][5:]
    return o["type"]


def _norm(v: Any) -> Any:
    if isinstance(v, str) and len(v) == 42 and v.startswith("0x"):
        return Web3.to_checksum_address(v)
    if isinstance(v, (list, tuple)):
        return type(v)(_norm(x) for x in v)
    return v


def multicall(fns: list) -> list:
    """Run many view calls in ONE eth_call via Multicall3. Failed sub-calls return None.

    Falls back to one call each if Multicall3 isn't deployed on the RPC's chain.
    """
    if not fns:
        return []
    if not _has_multicall():
        return [fn.call() for fn in fns]
    mc = w3().eth.contract(address=MULTICALL3, abi=_MULTICALL3_ABI)
    res = mc.functions.aggregate3([(fn.address, True, fn._encode_transaction_data()) for fn in fns]).call()
    out = []
    for fn, (ok, data) in zip(fns, res):
        if not ok:
            out.append(None)
            continue
        vals = w3().codec.decode([_abi_type(o) for o in fn.abi["outputs"]], data)
        vals = _norm(tuple(vals))
        out.append(vals[0] if len(vals) == 1 else vals)
    return out


def cs(a: str) -> str:
    return Web3.to_checksum_address(a)


@lru_cache
def vault(key: str):
    if key not in ("vaultA", "vaultB"):
        raise ValueError(f"unknown vault {key!r}")
    return w3().eth.contract(address=cs(deployments()[key]), abi=abis()["AgentVault"])


@lru_cache
def registry():
    return w3().eth.contract(address=cs(deployments()["vaultRegistry"]), abi=abis()["VaultRegistry"])


@lru_cache
def identity():
    return w3().eth.contract(address=cs(deployments()["identityRegistry"]), abi=abis()["IdentityRegistry"])


@lru_cache
def reputation():
    return w3().eth.contract(address=cs(deployments()["reputationRegistry"]), abi=abis()["ReputationRegistry"])


@lru_cache
def usdc():
    return w3().eth.contract(address=cs(deployments()["usdc"]), abi=ERC20_ABI)


def merchant(key: str) -> dict:
    """{'agentId', 'wallet', ...} for 'good' or 'rogue'."""
    return deployments()["merchants"][key]


def load_account(env_var: str) -> LocalAccount:
    pk = os.getenv(env_var)
    if not pk:
        raise RuntimeError(f"{env_var} missing from .env")
    return Account.from_key(pk)


# ----------------------------------------------------------------------------- sending

_nonce_locks: dict[str, threading.Lock] = {}
_nonce_locks_guard = threading.Lock()


def _lock_for(address: str) -> threading.Lock:
    with _nonce_locks_guard:
        return _nonce_locks.setdefault(address, threading.Lock())


@dataclass
class TxResult:
    label: str
    tx_hash: str
    snowtrace: str
    status: int
    confirm_ms: int
    gas_used: int
    effective_gas_price_wei: int
    cost_avax: str
    block: int
    events: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "label": self.label,
            "txHash": self.tx_hash,
            "snowtrace": self.snowtrace,
            "status": "success" if self.status == 1 else "reverted",
            "confirmMs": self.confirm_ms,
            "gasUsed": self.gas_used,
            "effectiveGasPriceWei": self.effective_gas_price_wei,
            "costAVAX": self.cost_avax,
            "block": self.block,
            "events": self.events,
        }


def _jsonable(v: Any) -> Any:
    if isinstance(v, (bytes, bytearray)):
        return Web3.to_hex(v)
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2**53:
        return str(v)
    return v


def decode_vault_events(receipt) -> list[dict]:
    """Decode every AgentVault event in a receipt (from either vault)."""
    out = []
    vault_addrs = {cs(deployments()["vaultA"]), cs(deployments()["vaultB"])}
    contract = vault("vaultA")
    for name in VAULT_EVENT_NAMES:
        for log in getattr(contract.events, name)().process_receipt(receipt, errors=DISCARD):
            if cs(log["address"]) not in vault_addrs:
                continue
            args = {k: _jsonable(v) for k, v in dict(log["args"]).items()}
            if log["event"] == "PolicyViolation":
                args["reasonLabel"] = reason_label(args["reason"])
            if log["event"] == "MerchantReported":
                args["reasonLabel"] = reason_label(args["reason"])
            out.append({"event": log["event"], "address": log["address"], "logIndex": log["logIndex"], "args": args})
    out.sort(key=lambda e: e["logIndex"])
    return out


def send_vault_tx(account: LocalAccount, fn, label: str) -> TxResult:
    """Sign and send an AgentVault call with gas = 500_000 (no estimation), wait, and measure.

    confirm_ms is wall-clock from just before eth_sendRawTransaction to receipt availability.
    """
    client = w3()
    with _lock_for(account.address):
        block = client.eth.get_block("latest")
        tip = client.eth.max_priority_fee
        tx = fn.build_transaction({
            "from": account.address,
            "chainId": CHAIN_ID,
            "nonce": client.eth.get_transaction_count(account.address, "pending"),
            "gas": VAULT_GAS_LIMIT,
            "maxFeePerGas": block["baseFeePerGas"] * 2 + tip,
            "maxPriorityFeePerGas": tip,
        })
        assert tx["gas"] == VAULT_GAS_LIMIT
        signed = account.sign_transaction(tx)
        t0 = time.perf_counter()
        h = client.eth.send_raw_transaction(signed.raw_transaction)
        receipt = client.eth.wait_for_transaction_receipt(h, timeout=120, poll_latency=0.1)
        confirm_ms = int((time.perf_counter() - t0) * 1000)

    gas_used = int(receipt["gasUsed"])
    price = int(receipt.get("effectiveGasPrice", 0))
    return TxResult(
        label=label,
        tx_hash=Web3.to_hex(h),
        snowtrace=tx_url(h),
        status=int(receipt["status"]),
        confirm_ms=confirm_ms,
        gas_used=gas_used,
        effective_gas_price_wei=price,
        cost_avax=f"{Decimal(gas_used * price) / Decimal(10**18):.12f}",
        block=int(receipt["blockNumber"]),
        events=decode_vault_events(receipt),
    )
