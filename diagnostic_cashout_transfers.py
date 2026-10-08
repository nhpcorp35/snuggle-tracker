"""Live check for the alchemy_getAssetTransfers cashout detector.

Compares transfers found by the new indexed query against cashout
entries the production tracker already logged with the old chunked
eth_getLogs scan. Read-only; does not import app.py (no threads).
Run on snuggle-scratch: python diagnostic_cashout_transfers.py
"""
import os, json, urllib.request
import requests
from snuggle_adapter import VAULT_ADDRESS, MAXFI_VAULT_ADDRESS

RPC = os.environ["ALCHEMY_BASE"]
WALLET = os.environ.get("DEFAULT_WALLET") or "0xc33Fc161686ED2B8649162Ff9BfC3ED3a7f24801"
WALLET_MAXFI = os.environ.get("DEFAULT_WALLET_MAXFI") or WALLET
calls = 0

def rpc(method, params):
    global calls
    calls += 1
    d = requests.post(RPC, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=30).json()
    if "error" in d:
        raise RuntimeError(d["error"])
    return d["result"]

def transfers(frm, to, vault, wallet, contracts):
    out, key = [], None
    while True:
        p = {"fromBlock": hex(frm), "toBlock": hex(to), "fromAddress": vault, "toAddress": wallet,
             "contractAddresses": contracts, "category": ["erc20"], "excludeZeroValue": True, "maxCount": hex(1000)}
        if key:
            p["pageKey"] = key
        r = rpc("alchemy_getAssetTransfers", [p])
        out += r["transfers"]
        key = r.get("pageKey")
        if not key:
            return out

import base64
req = urllib.request.Request("https://snuggle.lptracker.info/api/cashout-log")
if os.environ.get("PASSWORD"):
    req.add_header("Authorization", "Basic " + base64.b64encode((":" + os.environ["PASSWORD"]).encode()).decode())
with urllib.request.urlopen(req, timeout=30) as f:
    log = json.load(f)["entries"]
head = int(rpc("eth_blockNumber", []), 16)
print(f"production log entries: {len(log)}; head block {head}")

cases = [("snuggle", VAULT_ADDRESS, WALLET), ("maxfi", MAXFI_VAULT_ADDRESS, WALLET_MAXFI)]
ok = True
for proto, vault, wallet in cases:
    mine = [e for e in log if e["protocol"] == proto]
    if mine:
        lo = min(e["block_number"] for e in mine) - 1
        hi = max(e["block_number"] for e in mine) + 1
        contracts = sorted({e["token_address"] for e in mine})
    else:
        lo, hi, contracts = head - 302400, head, []  # ~7 days, no tokens known
    if not contracts:
        print(f"[{proto}] no logged entries to compare; skipping comparison")
        continue
    got = transfers(lo, hi, vault, wallet, contracts)
    got_keys = {(t["hash"].lower(), t["rawContract"]["address"].lower(), int(t["rawContract"]["value"], 16)) for t in got}
    print(f"[{proto}] blocks {lo}-{hi} ({hi-lo} blocks), {len(contracts)} tokens: "
          f"new query found {len(got)} transfers; production logged {len(mine)}")
    missing = 0
    for e in mine:
        hit = any(k[0] == e["tx_hash"].lower() and k[1] == e["token_address"].lower() for k in got_keys)
        if not hit:
            missing += 1
            print(f"  MISSING: {e['tx_hash']} {e['token_symbol']} {e['amount']}")
    print(f"[{proto}] {len(mine) - missing}/{len(mine)} production entries matched")
    ok &= missing == 0
print(f"RPC calls used by this diagnostic: {calls}")
print("RESULT:", "PASS" if ok else "FAIL")
