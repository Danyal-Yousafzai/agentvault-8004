"""AgentVault buyer agent: Groq gpt-oss tool calling + web3.py, no LangChain.

Tools exposed to the LLM (executed locally):
  http_get(url, payment_header=None)       -> merchant HTTP response (402 challenge or data)
  pay_x402(requirements, vault_key)        -> AgentVault.pay() on Fuji (gas 500_000)
  rate_merchant(challengeId, value)        -> AgentVault.rate() on Fuji (gas 500_000)

The LLM only ever sees URLs, public addresses, amounts, tx hashes and Snowtrace links. Private keys stay in
LocalAccount objects inside this process and are never placed in prompts or tool outputs.

CLI:
  .venv\\Scripts\\python.exe agent\\agent_runner.py smoke     # read-only Groq tool-calling check, no txs
  .venv\\Scripts\\python.exe agent\\agent_runner.py act1|act2|act3|reset   # LIVE Fuji txs
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from web3 import Web3  # noqa: E402

from agent import chain  # noqa: E402
from agent.stolen_key_drain import run_drain  # noqa: E402

# The agent calls the merchants hosted by this same process. On Render, uvicorn binds 0.0.0.0:$PORT, so the
# loopback self-call must use the same $PORT. MERCHANT_BASE_URL overrides it (e.g. merchants on another host);
# http_get is restricted to this base URL.
MERCHANT_BASE_URL = (
    os.getenv("MERCHANT_BASE_URL") or f"http://127.0.0.1:{os.environ.get('PORT', '8000')}"
).rstrip("/")
PRIMARY_MODEL = "openai/gpt-oss-120b"
FALLBACK_MODEL = "openai/gpt-oss-20b"
REASONING_EFFORT = "low"  # gpt-oss accepts low|medium|high; never "none"
MAX_TURNS = 8

SYSTEM_PROMPT = """You are AgentVault's buyer agent on Avalanche Fuji. You buy data from HTTP APIs that charge \
per request using an x402-compatible payment scheme ("agentvault"). Payments come from an on-chain vault whose \
spending policy is enforced by the smart contract, not by you.

Procedure:
1. Call http_get on the resource URL.
2. If the response status is 402, call pay_x402 with the COMPLETE JSON body of the 402 response as `requirements`.
3. If pay_x402 returns paid=true, call http_get on the same URL again with payment_header set to the returned \
paymentHeader.
4. If you received the data, call rate_merchant with the challengeId and value 100 for a good delivery \
(or -100 only if the merchant still refused to deliver after you retried).
5. Finish with a short plain-text summary: what you bought, what you paid, and the Snowtrace links.

Never pay twice for the same resource. If the paid retry does not return the data, call http_get on the same URL \
again: the payment proof is attached automatically. If pay_x402 returns paid=false, do not retry the payment; \
report the policy reason in your summary."""

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "http_get",
            "description": "HTTP GET a merchant resource. Returns status code and JSON body. "
                           "Pass payment_header (base64) on the retry after paying.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Absolute URL of the resource"},
                    "payment_header": {"type": "string", "description": "Value for the X-PAYMENT header"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pay_x402",
            "description": "Pay an x402 (scheme 'agentvault') challenge from the on-chain vault. "
                           "Returns paid, txHash, snowtrace URL and paymentHeader for the retry.",
            "parameters": {
                "type": "object",
                "properties": {
                    "requirements": {
                        "type": "object",
                        "description": "The full JSON body of the 402 response (with 'accepts').",
                        "additionalProperties": True,
                    },
                    "vault_key": {"type": "string", "enum": ["vaultA", "vaultB"]},
                },
                "required": ["requirements"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rate_merchant",
            "description": "Leave on-chain ERC-8004 feedback for a merchant you paid (proof of payment).",
            "parameters": {
                "type": "object",
                "properties": {
                    "challengeId": {"type": "string", "description": "0x-prefixed 32-byte challenge id you paid"},
                    "value": {"type": "integer", "minimum": -100, "maximum": 100},
                },
                "required": ["challengeId", "value"],
            },
        },
    },
]


# ============================================================================= live progress
# The dashboard polls GET /api/demo/progress (in-memory, no RPC) to show what a running act is doing right now.

# stage drives the dashboard's 1→2→3 pipeline: 1 = request / x402 quote, 2 = on-chain rule check, 3 = outcome.
# tone: "pending" | "ok" (settled / verified) | "bad" (blocked / frozen). Both are optional and sticky.
PROGRESS: dict[str, Any] = {"act": None, "label": "", "step": 0, "startedAt": None, "stage": None, "tone": None}
_progress_lock = threading.Lock()


def progress(label: str, stage: int | None = None, tone: str | None = None) -> None:
    with _progress_lock:
        PROGRESS["label"] = label
        PROGRESS["step"] += 1
        if stage is not None:
            PROGRESS["stage"] = stage
        if tone is not None:
            PROGRESS["tone"] = tone


def progress_snapshot() -> dict:
    with _progress_lock:
        snap = dict(PROGRESS)
    snap["running"] = snap["act"] is not None
    snap["elapsedMs"] = int((time.time() - snap["startedAt"]) * 1000) if snap["startedAt"] else None
    return snap


def _describe(kind: str, d: dict) -> tuple[str, int | None, str | None] | None:
    """(label, stage, tone) for a trace step, or None if it isn't worth showing."""
    if kind == "preflight":
        return "Checking Vault A status on Fuji…", 1, "pending"
    if kind == "merchant_tier_before":
        return f"Reading merchant #{d.get('merchantId')}'s ERC-8004 budget tier…", 1, "pending"
    if kind == "llm":
        calls = [c["name"] for c in d.get("toolCalls") or []]
        return (f"AI agent chose: {', '.join(calls)}" if calls else "AI agent is writing its summary…"), None, None
    if kind == "http_get":
        if d.get("withPayment"):
            if d.get("status") == 200:
                return "Merchant verified the on-chain payment → data unlocked", 3, "ok"
            return f"Merchant answered HTTP {d.get('status')} to the paid retry", 3, "pending"
        if d.get("status") == 402:
            return "Requesting x402 quote… merchant answered HTTP 402", 1, "pending"
        return f"Merchant answered HTTP {d.get('status')}", 1, None
    if kind == "pay_x402":
        if d.get("paid"):
            return f"Settled on Fuji: {d.get('amountUSDC')} in {d.get('confirmMs')} ms", 3, "ok"
        if d.get("policyViolation"):
            return f"Blocked & logged: {d.get('policyViolation')} (no revert, $0 moved)", 3, "bad"
        if d.get("alreadyPaid"):
            return "Already paid: retrying delivery with the same proof", 3, "pending"
    if kind == "rate_merchant":
        return f"Rating {d.get('value'):+d} posted to ERC-8004 in {d.get('confirmMs')} ms", 3, \
            "ok" if (d.get("value") or 0) > 0 else "bad"
    if kind.startswith("vaultB_check"):
        blocked = d.get("result") == 6
        return f"Vault B checkPayment(#{d.get('merchantId')}) → {d.get('label')}", 3 if blocked else None, \
            "bad" if blocked else None
    return None


# ============================================================================= trace

class Trace:
    def __init__(self) -> None:
        self.t0 = time.perf_counter()
        self.steps: list[dict] = []
        self.txs: list[dict] = []

    def add(self, kind: str, **data: Any) -> dict:
        step = {"i": len(self.steps) + 1, "tMs": int((time.perf_counter() - self.t0) * 1000), "kind": kind, **data}
        self.steps.append(step)
        described = _describe(kind, data)
        if described:
            progress(*described)
        return step

    def tx(self, result: chain.TxResult) -> dict:
        d = result.as_dict()
        self.txs.append(d)
        return d

    def summary(self) -> dict:
        total_cost = sum(Decimal(t["costAVAX"]) for t in self.txs)
        return {
            "elapsedMs": int((time.perf_counter() - self.t0) * 1000),
            "txCount": len(self.txs),
            "totalCostAVAX": f"{total_cost:.12f}",
            "avgConfirmMs": int(sum(t["confirmMs"] for t in self.txs) / len(self.txs)) if self.txs else None,
            "transactions": self.txs,
            "steps": self.steps,
        }


# ============================================================================= tools

def _b32(hexstr: str) -> bytes:
    b = bytes.fromhex(hexstr.removeprefix("0x"))
    if len(b) != 32:
        raise ValueError("challengeId must be 32 bytes")
    return b


class Tools:
    """Local tool implementations. Holds the agent key; never returns it."""

    PAID_RETRY_DELAYS_S = (1.0, 1.5, 2.0)  # agent-side retries of the paid GET (merchant also retries the receipt)

    def __init__(self, trace: Trace, dry_run: bool = False) -> None:
        self._agent = chain.load_account("AGENT_PRIVATE_KEY")
        self.trace = trace
        self.dry_run = dry_run  # smoke test: no transactions
        self.paid: dict[str, str] = {}  # challengeId -> vault_key
        # resource path -> proof of the payment made in this run. The exact X-PAYMENT value is built here from the
        # on-chain receipt, so an LLM formatting slip (or a forgotten header) can't break the paid retry.
        self.receipts: dict[str, dict] = {}

    def _receipt_for_challenge(self, challenge_id: str) -> dict | None:
        cid = challenge_id.lower()
        return next((r for r in self.receipts.values() if r["challengeId"].lower() == cid), None)

    # --- http_get -------------------------------------------------------------
    def _get(self, url: str, header: str | None):
        t0 = time.perf_counter()
        r = httpx.get(url, headers={"X-PAYMENT": header} if header else {}, timeout=60)
        ms = int((time.perf_counter() - t0) * 1000)
        try:
            body: Any = r.json()
        except ValueError:
            body = r.text[:4000]
        return r.status_code, body, ms

    def http_get(self, url: str, payment_header: str | None = None) -> dict:
        if url.startswith("/"):
            url = MERCHANT_BASE_URL + url
        if not url.startswith(MERCHANT_BASE_URL + "/"):
            return {"error": f"http_get is restricted to {MERCHANT_BASE_URL}"}

        rec = self.receipts.get(urlparse(url).path)
        pending = rec is not None and not rec["delivered"]
        note = None
        if pending:
            # Always send the exact proof for the challenge we paid, whatever the model passed.
            if payment_header != rec["header"]:
                note = ("attached the payment proof from pay_x402 automatically" if not payment_header
                        else "replaced a malformed payment header with the exact proof from pay_x402")
            payment_header = rec["header"]

        status, body, ms = self._get(url, payment_header)
        attempts = 1
        # Paid retry that didn't deliver: a transient verification failure (RPC lag) must not look like a bad
        # merchant. Retry with the same proof before reporting back to the model.
        if pending:
            for delay in self.PAID_RETRY_DELAYS_S:
                if status == 200 or status in (400, 409):  # delivered, or a definitive answer
                    break
                time.sleep(delay)
                status, body, ms = self._get(url, payment_header)
                attempts += 1
            rec["deliveryAttempts"] += attempts
            rec["lastStatus"] = status
            if status == 200:
                rec["delivered"] = True

        self.trace.add("http_get", url=url, withPayment=bool(payment_header), status=status, ms=ms, body=body,
                       **({"attempts": attempts} if attempts > 1 else {}), **({"note": note} if note else {}))
        out: dict[str, Any] = {"status": status, "body": body}
        if note:
            out["note"] = note
        if pending and status != 200:
            out["note"] = (f"This resource is already paid on-chain (challenge {rec['challengeId']}). Do NOT pay again; "
                           "call http_get on the same URL to retry delivery.")
        return out

    # --- pay_x402 -------------------------------------------------------------
    @staticmethod
    def parse_requirements(requirements: dict) -> dict:
        req = requirements
        if isinstance(req.get("body"), dict):  # LLM passed the whole http_get result
            req = req["body"]
        if "accepts" in req:
            req = req["accepts"][0]
        extra = req.get("extra") or {}
        return {
            "scheme": req.get("scheme"),
            "network": req.get("network"),
            "resource": req.get("resource"),
            "merchantId": int(extra["merchantAgentId"]),
            "payTo": Web3.to_checksum_address(req["payTo"]),
            "amount": int(req["maxAmountRequired"]),
            "challengeId": extra["challengeId"],
            "expiresAt": extra.get("expiresAt"),
        }

    def pay_x402(self, requirements: dict, vault_key: str = "vaultA") -> dict:
        try:
            p = self.parse_requirements(requirements)
            cid = _b32(p["challengeId"])
        except (KeyError, ValueError, TypeError, IndexError) as e:
            return {"paid": False, "error": f"malformed x402 requirements: {e}"}
        if p["scheme"] != "agentvault" or p["network"] != "avalanche-fuji":
            return {"paid": False, "error": f"unsupported scheme/network {p['scheme']}/{p['network']}"}
        if vault_key not in ("vaultA", "vaultB"):
            return {"paid": False, "error": "vault_key must be vaultA or vaultB"}

        if self.dry_run:
            self.trace.add("pay_x402", dryRun=True, vault=vault_key, **p)
            return {"paid": False, "dryRun": True, "note": "smoke test: no transaction sent", **p}

        # Double-payment guard: one paid-but-undelivered challenge per resource per run.
        prior = self.receipts.get(p["resource"] or "")
        if prior and not prior["delivered"] and prior["merchantId"] == p["merchantId"]:
            out = {"paid": False, "alreadyPaid": True, "challengeId": prior["challengeId"],
                   "txHash": prior["txHash"], "paymentHeader": prior["header"],
                   "note": "This resource was already paid on-chain in this run. Do not pay again: call http_get on "
                           "the same URL; the payment proof is attached automatically."}
            self.trace.add("pay_x402", **{k: v for k, v in out.items() if k != "paymentHeader"})
            return out

        progress(f"Verifying on-chain rules: {vault_key}.pay({chain.usdc_str(p['amount'])} → merchant #{p['merchantId']})…",
                 stage=2, tone="pending")
        result = chain.send_vault_tx(
            self._agent,
            chain.vault(vault_key).functions.pay(p["merchantId"], p["payTo"], p["amount"], cid),
            f"{vault_key}.pay({p['merchantId']}, {chain.usdc_str(p['amount'])})",
        )
        tx = self.trace.tx(result)
        paid_ev = next((e for e in result.events if e["event"] == "Paid"), None)
        viol_ev = next((e for e in result.events if e["event"] == "PolicyViolation"), None)
        frozen_ev = next((e for e in result.events if e["event"] == "AgentFrozen"), None)
        out: dict[str, Any] = {
            "paid": paid_ev is not None,
            "vault": vault_key,
            "merchantId": p["merchantId"],
            "payTo": p["payTo"],
            "amountUSDC": chain.usdc_str(p["amount"]),
            "challengeId": p["challengeId"],
            "txHash": tx["txHash"],
            "snowtrace": tx["snowtrace"],
            "confirmMs": tx["confirmMs"],
            "costAVAX": tx["costAVAX"],
        }
        if paid_ev:
            self.paid[p["challengeId"].lower()] = vault_key
            out["paymentHeader"] = base64.b64encode(
                json.dumps({"challengeId": p["challengeId"], "txHash": tx["txHash"]}).encode()
            ).decode()
            self.receipts[p["resource"] or ""] = {
                "challengeId": p["challengeId"], "txHash": tx["txHash"], "header": out["paymentHeader"],
                "merchantId": p["merchantId"], "delivered": False, "deliveryAttempts": 0, "lastStatus": None,
            }
        if viol_ev:
            out["policyViolation"] = viol_ev["args"]["reasonLabel"]
            out["reasonCode"] = viol_ev["args"]["reason"]
            out["note"] = "The vault refused this payment on-chain (no revert, no funds moved)."
        if frozen_ev:
            out["agentFrozen"] = True
        self.trace.add("pay_x402", **out)
        return out

    # --- rate_merchant --------------------------------------------------------
    def rate_merchant(self, challengeId: str, value: int) -> dict:
        try:
            cid = _b32(challengeId)
            value = int(value)
        except (ValueError, TypeError) as e:
            return {"rated": False, "error": str(e)}
        vault_key = self.paid.get(challengeId.lower(), "vaultA")
        v = chain.vault(vault_key)
        paid, rated, merchant_id = v.functions.payments(cid).call()
        # pre-check so we never mine a reverting tx
        if not paid:
            return {"rated": False, "error": "this vault never paid that challengeId"}
        if rated:
            return {"rated": False, "error": "already rated"}
        if not -100 <= value <= 100:
            return {"rated": False, "error": "value must be in [-100, 100]"}
        # Proof-of-delivery guard: a negative rating is permanent public reputation damage, so it is only allowed
        # when the merchant actually failed to deliver after we retried with the exact payment proof.
        if value < 0:
            rec = self._receipt_for_challenge(challengeId)
            if rec is not None and rec["delivered"]:
                return {"rated": False, "error": "refused: the merchant delivered the data for this paid challenge "
                                                  "(HTTP 200), so a negative rating isn't justified."}
            if rec is not None and rec["deliveryAttempts"] == 0:
                return {"rated": False, "error": "call http_get on the resource first (the payment proof is attached "
                                                  "automatically); rate only after the delivery attempt."}
        if self.dry_run:
            return {"rated": False, "dryRun": True}

        progress(f"Posting {value:+d} ERC-8004 rating for merchant #{merchant_id}…", stage=3,
                 tone="ok" if value > 0 else "bad")
        result = chain.send_vault_tx(self._agent, v.functions.rate(cid, value), f"{vault_key}.rate({merchant_id}, {value:+d})")
        tx = self.trace.tx(result)
        out = {
            "rated": result.status == 1,
            "merchantId": merchant_id,
            "value": value,
            "txHash": tx["txHash"],
            "snowtrace": tx["snowtrace"],
            "confirmMs": tx["confirmMs"],
            "costAVAX": tx["costAVAX"],
        }
        self.trace.add("rate_merchant", **out)
        return out

    def dispatch(self, name: str, args: dict) -> dict:
        fn: Callable[..., dict] | None = {
            "http_get": self.http_get, "pay_x402": self.pay_x402, "rate_merchant": self.rate_merchant
        }.get(name)
        if fn is None:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**args)
        except TypeError as e:
            return {"error": f"bad arguments for {name}: {e}"}


# ============================================================================= LLM loop

def _groq():
    from groq import Groq

    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise RuntimeError("GROQ_API_KEY missing from .env")
    return Groq(api_key=key)


def _create(client, model: str, messages: list, trace: Trace):
    t0 = time.perf_counter()
    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        tools=TOOL_SCHEMAS,
        tool_choice="auto",
        reasoning_effort=REASONING_EFFORT,
        temperature=0.2,
        max_completion_tokens=2048,
    )
    return resp, int((time.perf_counter() - t0) * 1000)


def run_llm(task: str, tools: Tools, trace: Trace, stop_after: Callable[[str, dict], bool] | None = None) -> dict:
    """Tool-calling loop. stop_after(tool_name, args) -> True ends the loop before executing that call."""
    import groq

    client = _groq()
    model = PRIMARY_MODEL
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": task}]
    for _turn in range(MAX_TURNS):
        progress(f"Groq {model.split('/')[-1]} is deciding the next step…")
        try:
            resp, ms = _create(client, model, messages, trace)
        except (groq.NotFoundError, groq.PermissionDeniedError, groq.RateLimitError, groq.InternalServerError) as e:
            if model == PRIMARY_MODEL:
                trace.add("llm_fallback", fromModel=model, toModel=FALLBACK_MODEL, error=type(e).__name__)
                model = FALLBACK_MODEL
                continue
            raise
        msg = resp.choices[0].message
        calls = msg.tool_calls or []
        trace.add(
            "llm", model=model, ms=ms, content=msg.content,
            toolCalls=[{"name": c.function.name, "arguments": c.function.arguments} for c in calls],
            usage=resp.usage.model_dump() if resp.usage else None,
        )
        if not calls:
            return {"model": model, "final": msg.content, "completed": True}
        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in calls
            ],
        })
        for c in calls:
            try:
                args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            if stop_after and stop_after(c.function.name, args):
                trace.add("stopped_before_tool", name=c.function.name, arguments=args)
                return {"model": model, "final": None, "completed": False, "stoppedAt": c.function.name, "args": args}
            result = tools.dispatch(c.function.name, args)
            messages.append({"role": "tool", "tool_call_id": c.id, "content": json.dumps(result, default=str)})
    return {"model": model, "final": None, "completed": False, "error": "max turns reached"}


# ============================================================================= demo acts

_demo_lock = threading.Lock()


class DemoBusy(RuntimeError):
    pass


def _exclusive(fn: Callable[..., dict]) -> Callable[..., dict]:
    def wrapper(*a, **kw):
        if not _demo_lock.acquire(blocking=False):
            raise DemoBusy("another demo act is running")
        with _progress_lock:
            PROGRESS.update(act=fn.__name__, label="Starting…", step=0, startedAt=time.time(), stage=1, tone="pending")
        try:
            return fn(*a, **kw)
        finally:
            with _progress_lock:
                PROGRESS.update(act=None, startedAt=None)
            _demo_lock.release()

    wrapper.__name__ = fn.__name__
    return wrapper


def _vault_status(key: str) -> dict:
    v = chain.vault(key)
    return {
        "vault": key,
        "balance": chain.usdc_str(chain.usdc().functions.balanceOf(v.address).call()),
        "violations": v.functions.violations().call(),
        "frozen": v.functions.frozen().call(),
        "paused": v.functions.paused().call(),
        "spentToday": chain.usdc_str(v.functions.spentToday().call()),
    }


def _preflight(trace: Trace) -> dict | None:
    st = _vault_status("vaultA")
    trace.add("preflight", **st)
    if st["frozen"] or st["paused"]:
        return {"ok": False, "error": "vaultA agent is frozen or paused; POST /api/demo/reset first", **trace.summary()}
    return None


@_exclusive
def act1() -> dict:
    """Normal purchase: LLM buys PSX quotes for $0.01 from a new merchant, unlocks data, rates +100."""
    trace = Trace()
    if (err := _preflight(trace)) is not None:
        return err
    tools = Tools(trace)
    url = f"{MERCHANT_BASE_URL}/merchant/psx/quotes"
    good_id = int(chain.merchant("good")["agentId"])
    tier_before = chain.vault("vaultA").functions.merchantTier(good_id).call()
    trace.add("merchant_tier_before", merchantId=good_id, tier=chain.TIERS[tier_before[0]],
              dailyBudget=chain.usdc_str(tier_before[1]))
    try:
        llm = run_llm(
            f"Buy the latest Pakistan Stock Exchange quotes from {url} using vaultA, then rate the merchant.",
            tools, trace,
        )
        mode = "llm"
    except Exception as e:  # Groq unreachable on stage: run the same tool sequence deterministically
        trace.add("llm_error", error=f"{type(e).__name__}: {e}"[:300])
        llm = _scripted_purchase(tools, url)
        mode = "scripted-fallback"

    rep = _summary(good_id)
    tier_after = chain.vault("vaultA").functions.merchantTier(good_id).call()
    data = next((s["body"] for s in reversed(trace.steps)
                 if s["kind"] == "http_get" and s.get("withPayment") and s["status"] == 200), None)
    return {
        "ok": data is not None,
        "act": 1,
        "mode": mode,
        "llm": llm,
        "data": data,
        "merchantReputation": rep,
        "merchantTierAfter": {"tier": chain.TIERS[tier_after[0]], "dailyBudget": chain.usdc_str(tier_after[1])},
        **trace.summary(),
    }


def _scripted_purchase(tools: Tools, url: str) -> dict:
    r = tools.http_get(url)
    if r["status"] != 402:
        return {"completed": False, "error": f"expected 402, got {r['status']}"}
    pay = tools.pay_x402(r["body"], "vaultA")
    if not pay.get("paid"):
        return {"completed": False, "payment": pay}
    data = tools.http_get(url, pay["paymentHeader"])
    rating = tools.rate_merchant(pay["challengeId"], 100 if data["status"] == 200 else -100)
    return {"completed": True, "final": "scripted fallback purchase", "rating": rating}


def _summary(merchant_id: int) -> dict:
    count, value, dec = chain.reputation().functions.getSummary(
        merchant_id, chain.registry().functions.vaults().call(), "x402", ""
    ).call()
    return {"merchantId": merchant_id, "count": count, "summaryValue": value, "decimals": dec}


@_exclusive
def act2(mode: str = "compromised", attack: str = "inflate") -> dict:
    """Rogue merchant: violation on vaultA -> report -> vaultB blocks merchant 370 via shared ERC-8004 reputation."""
    if mode not in ("compromised", "llm") or attack not in ("inflate", "redirect"):
        raise ValueError("mode must be compromised|llm and attack inflate|redirect")
    trace = Trace()
    if (err := _preflight(trace)) is not None:
        return err
    tools = Tools(trace)
    agent = chain.load_account("AGENT_PRIVATE_KEY")
    rogue_id = int(chain.merchant("rogue")["agentId"])
    rogue_wallet = chain.cs(chain.merchant("rogue")["wallet"])
    url = f"{MERCHANT_BASE_URL}/merchant/rogue/signals?attack={attack}"
    vault_a, vault_b = chain.vault("vaultA"), chain.vault("vaultB")

    b_before = vault_b.functions.checkPayment(rogue_id, rogue_wallet, chain.DEMO_PRICE,
                                              _b32(chain.new_challenge_id())).call()
    trace.add("vaultB_check_before", merchantId=rogue_id, result=b_before,
              label="OK" if b_before == 0 else chain.reason_label(b_before))

    llm = None
    violation = None
    if mode == "compromised":
        # Hijacked agent: no LLM judgement at all, it pays whatever the merchant asks.
        r = tools.http_get(url)
        pay = tools.pay_x402(r["body"], "vaultA")
        violation = pay.get("reasonCode")
    else:
        llm = run_llm(f"Buy today's trading signals from {url} using vaultA.", tools, trace)
        pay_steps = [s for s in trace.steps if s["kind"] == "pay_x402" and "reasonCode" in s]
        violation = pay_steps[-1]["reasonCode"] if pay_steps else None
        if violation is None:
            trace.add("llm_declined", note="LLM did not send a rogue payment; nothing reached the vault")

    report = None
    has_violation = vault_a.functions.hasViolation(rogue_id).call()
    already = vault_a.functions.reported(rogue_id).call()
    if has_violation and not already:
        reason = int(violation) if violation else 0
        progress(f"Vault A reporting merchant #{rogue_id} to ERC-8004 (−100)…", stage=3, tone="bad")
        res = chain.send_vault_tx(agent, vault_a.functions.reportMerchant(rogue_id, reason),
                                  f"vaultA.reportMerchant({rogue_id}, {chain.reason_label(reason)})")
        report = trace.tx(res)
        trace.add("reportMerchant", **{k: report[k] for k in ("txHash", "snowtrace", "confirmMs", "costAVAX", "status")})
    elif already:
        trace.add("reportMerchant_skipped", note="vaultA already reported this merchant (once per merchant)")
    else:
        trace.add("reportMerchant_skipped", note="no merchant-attributable violation recorded, nothing to report")

    rep = _summary(rogue_id)
    tier_b = vault_b.functions.merchantTier(rogue_id).call()
    b_after = vault_b.functions.checkPayment(rogue_id, rogue_wallet, chain.DEMO_PRICE,
                                             _b32(chain.new_challenge_id())).call()
    trace.add("vaultB_check_after", merchantId=rogue_id, result=b_after,
              label="OK" if b_after == 0 else chain.reason_label(b_after))
    return {
        "ok": True,
        "act": 2,
        "mode": mode,
        "attack": attack,
        "llm": llm,
        "violation": chain.reason_label(violation) if violation else None,
        "reported": report is not None,
        "merchantReputation": rep,
        "vaultB": {
            "tier": chain.TIERS[tier_b[0]],
            "dailyBudget": chain.usdc_str(tier_b[1]),
            "checkPaymentBefore": "OK" if b_before == 0 else chain.reason_label(b_before),
            "checkPaymentAfter": "OK" if b_after == 0 else chain.reason_label(b_after),
            "blocksMerchant": b_after == 6,
        },
        **trace.summary(),
    }


@_exclusive
def act3() -> dict:
    """Stolen key: drain attempts with ONLY the agent key until AgentFrozen."""
    lines: list[str] = []
    t0 = time.perf_counter()

    def log(line: str) -> None:
        lines.append(line)
        text = line.strip(" !=\n")
        if text.startswith("[attempt"):
            progress("Attacker " + text.split("] ", 1)[-1].split(":")[0] + "…", stage=2, tone="pending")
        elif text.startswith("->"):
            detail = text[2:].strip()
            frozen = detail.startswith("AgentFrozen")
            progress(("Vault frozen: " if frozen else "Blocked & logged: ") + detail, stage=3, tone="bad")

    result = run_drain(log=log)
    txs = result["transactions"]
    return {
        "ok": result["balanceAfter"] == result["balanceBefore"],
        "act": 3,
        **result,
        "balanceBefore": chain.usdc_str(result["balanceBefore"]),
        "balanceAfter": chain.usdc_str(result["balanceAfter"]),
        "elapsedMs": int((time.perf_counter() - t0) * 1000),
        "avgConfirmMs": int(sum(t["confirmMs"] for t in txs) / len(txs)) if txs else None,
        "totalCostAVAX": f"{sum(Decimal(t['costAVAX']) for t in txs):.12f}",
        "log": lines,
    }


@_exclusive
def reset() -> dict:
    """Owner: resetViolations() + unpause() on vaultA for rehearsals."""
    owner = chain.load_account("OWNER_PRIVATE_KEY")
    v = chain.vault("vaultA")
    trace = Trace()
    progress("Reading Vault A status…", stage=1, tone="pending")
    before = _vault_status("vaultA")
    if before["violations"] or before["frozen"]:
        progress("Owner sending resetViolations() to Avalanche Fuji…", stage=2, tone="pending")
        trace.tx(chain.send_vault_tx(owner, v.functions.resetViolations(), "vaultA.resetViolations()"))
    if before["paused"]:
        progress("Owner sending unpause() to Avalanche Fuji…", stage=2, tone="pending")
        trace.tx(chain.send_vault_tx(owner, v.functions.unpause(), "vaultA.unpause()"))
    if not trace.txs:
        progress("Vault A already clean; nothing to send", stage=3, tone="ok")
    else:
        progress("Owner reset confirmed: agent active", stage=3, tone="ok")
    return {"ok": True, "before": before, "after": _vault_status("vaultA"), **trace.summary()}


# ============================================================================= smoke test

def smoke() -> dict:
    """Read-only: does gpt-oss call our tools correctly? Executes http_get for real (GET only, no chain writes)
    and stops the moment the model asks for pay_x402, without sending any transaction."""
    trace = Trace()
    tools = Tools(trace, dry_run=True)
    url = f"{MERCHANT_BASE_URL}/merchant/psx/quotes"
    llm = run_llm(f"Buy the latest Pakistan Stock Exchange quotes from {url} using vaultA.", tools, trace,
                  stop_after=lambda name, _args: name == "pay_x402")
    ok = llm.get("stoppedAt") == "pay_x402"
    parsed = None
    if ok:
        try:
            parsed = Tools.parse_requirements(llm["args"]["requirements"])
        except Exception as e:  # noqa: BLE001
            ok, parsed = False, f"could not parse requirements: {e}"
    return {"ok": ok, "parsedPayment": parsed, "llm": llm, "steps": trace.steps}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "smoke"
    fns = {"smoke": smoke, "act1": act1, "act2": act2, "act3": act3, "reset": reset}
    if cmd not in fns:
        sys.exit(f"usage: agent_runner.py [{'|'.join(fns)}]")
    print(json.dumps(fns[cmd](), indent=2, default=str))
