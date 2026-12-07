#!/usr/bin/env python3
"""
Real-money Kalshi client with hard safety limits.

Credentials come only from environment variables (GitHub secrets):
  KALSHI_KEY_ID, KALSHI_PRIVATE_KEY (PEM text, Ed25519 or RSA)
Nothing here ever prints or saves the key.

  python3 live.py test     connection test: balance, one 1-contract post-only bid at 1c, then cancel it
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

HOST = "https://external-api.kalshi.com"
BASE = "/trade-api/v2"

# hard limits, checked on every order no matter which strategy asks
LIMITS = dict(max_order_dollars=15.0, max_contracts=100, max_open_orders=60)


class Kalshi:
    def __init__(self):
        self.key_id = os.environ.get("KALSHI_KEY_ID", "").strip()
        pem = os.environ.get("KALSHI_PRIVATE_KEY", "").strip()
        if not self.key_id or not pem:
            raise SystemExit("missing KALSHI_KEY_ID or KALSHI_PRIVATE_KEY")
        if "BEGIN" not in pem:          # pasted without header lines: assume base64 body of a PKCS8 key
            pem = "-----BEGIN PRIVATE KEY-----\n" + pem + "\n-----END PRIVATE KEY-----"
        self.key = serialization.load_pem_private_key(pem.encode(), password=None)

    def _sign(self, method, path):
        ts = str(int(time.time() * 1000))
        msg = (ts + method + path.split("?")[0]).encode()
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            sig = self.key.sign(msg)
        elif isinstance(self.key, rsa.RSAPrivateKey):
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        else:
            raise SystemExit("unsupported key type")
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def req(self, method, path, params=None, body=None):
        full = BASE + path
        url = HOST + full + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "User-Agent": "kalshi-scanner-live/1.0", **self._sign(method, full)}
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                txt = resp.read().decode()
                return resp.status, (json.loads(txt) if txt else {})
        except urllib.error.HTTPError as e:
            txt = e.read().decode()[:500]
            try:
                return e.code, json.loads(txt)
            except ValueError:
                return e.code, {"error": txt}

    # ---- account
    def balance(self):
        code, d = self.req("GET", "/portfolio/balance")
        return code, d

    def resting_orders(self):
        code, d = self.req("GET", "/portfolio/orders", {"status": "resting", "limit": 200})
        return d.get("orders") or [] if code == 200 else []

    # ---- orders
    def buy(self, ticker, side, count, price, post_only=True, tag="live", tif="good_till_canceled"):
        """Limit buy `count` contracts of `side` ('yes'/'no') at `price` dollars. Enforces LIMITS."""
        price_c = int(round(price * 100))
        if not (1 <= price_c <= 99):
            return 0, {"error": f"bad price {price}"}
        if count < 1 or count > LIMITS["max_contracts"] or count * price_c / 100 > LIMITS["max_order_dollars"]:
            return 0, {"error": f"order over limits: {count} @ {price_c}c"}
        if len(self.resting_orders()) >= LIMITS["max_open_orders"]:
            return 0, {"error": "too many open orders"}
        # V2 orders are quoted on the YES leg: buying YES is a bid at p, buying NO at p is an ask on YES at 1-p
        yes_c = price_c if side == "yes" else 100 - price_c
        body = {"ticker": ticker, "side": "bid" if side == "yes" else "ask", "count": f"{int(count)}.00",
                "price": f"{yes_c / 100:.4f}", "time_in_force": tif,
                "self_trade_prevention_type": "maker",
                "client_order_id": f"{tag}-{uuid.uuid4().hex[:16]}"}
        if post_only:
            body["post_only"] = True
        return self.req("POST", "/portfolio/events/orders", body=body)

    def move(self, dollars, src, dst):
        """Move cash between exchange shards (crypto markets live on their own shard). No clearing delay."""
        return self.req("POST", "/portfolio/intra_exchange_instance_transfer",
                        body={"amount": int(round(dollars * 10000)), "source": "event_contract",
                              "destination": "event_contract", "source_exchange_shard": int(src),
                              "destination_exchange_shard": int(dst)})

    def cancel(self, order_id, shard=None):
        code, d = self.req("DELETE", f"/portfolio/events/orders/{order_id}",
                           {"exchange_index": shard} if shard is not None else None)
        if code == 404 and shard is None:                 # orders live on their market's shard
            for sh in (2, 1, 3, 0):
                code, d = self.req("DELETE", f"/portfolio/events/orders/{order_id}", {"exchange_index": sh})
                if code == 200:
                    break
        return code, d

    def cancel_all(self):
        return self.req("DELETE", "/portfolio/events/orders")


def connection_test():
    out = dict(ts=datetime.now(timezone.utc).isoformat(), steps=[])
    def step(name, code, d, keep=("order_id", "client_order_id", "fill_count", "remaining_count", "reduced_by", "order", "error", "message", "code", "details")):
        slim = {k: v for k, v in (d or {}).items() if k in keep}
        if "order" in slim and isinstance(slim["order"], dict):
            o = slim["order"]
            slim["order"] = {k: o.get(k) for k in ("order_id", "ticker", "status", "side", "yes_price", "no_price",
                                                   "count", "remaining_count", "fill_count")}
        out["steps"].append(dict(step=name, http=code, result=slim))
    k = Kalshi()
    out["key_type"] = type(k.key).__name__
    code, d = k.balance()
    # the repo is public: record only that the call worked and whether funds exist, never the amount
    bal = (d or {}).get("balance") or 0
    # amounts stay private: only coarse flags and which exchange shards hold money
    out["steps"].append(dict(step="balance", http=code, funded=bool(bal), at_least_1=bal >= 100, at_least_50=bal >= 5000,
                             shards=[(x.get("exchange_index"), float(x.get("balance") or 0) > 0)
                                     for x in (d or {}).get("balance_breakdown") or []],
                             error=(d or {}).get("error") or (d or {}).get("message")))
    if code != 200:
        return out
    # pick an open, liquid market whose ask is well above 1c, so a 1c bid just rests
    code, d = k.req("GET", "/markets", {"status": "open", "series_ticker": "KXBTCD", "limit": 200})
    mk = None
    for m in d.get("markets") or []:
        ya = float(m.get("yes_ask_dollars") or 0)
        if ya >= 0.20:
            mk = m["ticker"]
            break
    out["test_market"] = mk
    if mk:
        c2, md = k.req("GET", f"/markets/{mk}")
        out["market_exchange_index"] = (md.get("market") or {}).get("exchange_index")
    if not mk:
        return out
    shard = out.get("market_exchange_index") or 0
    if shard:
        code, d = k.move(1.00, 0, shard)          # $1 to the market's shard for the test
        step(f"move $1 to shard {shard}", code, d, keep=("transfer_id", "error", "message", "code", "details"))
    code, d = k.buy(mk, "yes", 1, 0.01, post_only=True, tag="conntest")
    step("place 1 contract at 1c", code, d)
    oid = (d or {}).get("order_id") or ((d or {}).get("order") or {}).get("order_id")
    if oid:
        time.sleep(2)
        code, d = k.cancel(oid, shard)
        step("cancel", code, d)
        if code != 200:
            code, d = k.cancel(oid)
            step("cancel retry", code, d)
        c3, d3 = k.cancel_all()                      # belt and braces: nothing left resting after a test
        step("cancel all", c3, d3)
    out["ok"] = bool(oid) and code == 200
    return out


def fund_crypto(dollars):
    """One-off: move cash from the main shard to the crypto shard (2)."""
    kc = Kalshi()
    code, d = kc.move(dollars, 0, 2)
    return dict(ts=datetime.now(timezone.utc).isoformat(), http=code, ok=code == 200,
                error=(d or {}).get("error"))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        res = connection_test()
        json.dump(res, open("live_test.json", "w"), indent=1)
        print(json.dumps(res, indent=1))
    elif len(sys.argv) > 2 and sys.argv[1] == "fund":
        json.dump(fund_crypto(float(sys.argv[2])), open("live_test.json", "w"))
