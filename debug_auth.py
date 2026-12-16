"""
debug_auth.py — Tests multiple auth signing variants to find what Kalshi accepts.
Run with: python3 debug_auth.py
"""

import base64
import time
import requests
import warnings
warnings.filterwarnings("ignore")

from pathlib import Path
from dotenv import load_dotenv
import os

load_dotenv(Path(__file__).parent / ".env", override=True)

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.backends import default_backend

API_KEY_ID       = os.getenv("KALSHI_API_KEY_ID")
PRIVATE_KEY_PATH = os.getenv("KALSHI_PRIVATE_KEY_PATH", "kalshi_private_key.pem")

with open(PRIVATE_KEY_PATH, "rb") as f:
    private_key = serialization.load_pem_private_key(f.read(), password=None, backend=default_backend())

print(f"Key ID   : {API_KEY_ID}")
print(f"Key size : {private_key.key_size} bits\n")

ENDPOINTS = {
    "demo":   "https://demo-api.kalshi.co/trade-api/v2",
    "prod":   "https://api.elections.kalshi.com/trade-api/v2",
    "prod2":  "https://trading-api.kalshi.com/trade-api/v2",
}

def sign(ts: str, method: str, path: str, salt) -> str:
    msg = (ts + method.upper() + path).encode("utf-8")
    sig = private_key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=salt), hashes.SHA256())
    return base64.b64encode(sig).decode("utf-8")

def try_auth(label, base_url, path, ts_fn, salt, sign_path):
    ts = ts_fn()
    sig = sign(ts, "GET", sign_path, salt)
    headers = {
        "KALSHI-ACCESS-KEY":       API_KEY_ID,
        "KALSHI-ACCESS-SIGNATURE": sig,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "Content-Type": "application/json",
        "Accept":       "application/json",
    }
    try:
        r = requests.get(base_url + path, headers=headers, timeout=8)
        status = r.status_code
        body   = r.text[:120]
        ok     = "✅" if status == 200 else "❌"
        print(f"  {ok}  [{status}] {label}")
        if status == 200:
            print(f"       → {body}")
        return status == 200
    except Exception as e:
        print(f"  ❌  [ERR] {label}: {e}")
        return False

print("Testing auth variants...\n")

path        = "/portfolio/balance"
ms  = lambda: str(int(time.time() * 1000))
sec = lambda: str(int(time.time()))

found = False
for env_name, base_url in ENDPOINTS.items():
    for salt_name, salt in [("MAX", padding.PSS.MAX_LENGTH), ("DIGEST", padding.PSS.DIGEST_LENGTH)]:
        for ts_name, ts_fn in [("ms", ms), ("sec", sec)]:
            for sign_path_name, sp in [("short", path), ("full", "/trade-api/v2" + path)]:
                label = f"{env_name} | salt={salt_name} | ts={ts_name} | path={sign_path_name}"
                if try_auth(label, base_url, path, ts_fn, salt, sp):
                    print(f"\n🎯 WORKING CONFIG FOUND: {label}\n")
                    found = True
                    break
            if found: break
        if found: break
    if found: break

if not found:
    print("\n⚠️  No variant worked. Check:")
    print("  1. Kalshi API key is active (Settings → API Keys)")
    print("  2. Public key was uploaded correctly")
    print("  3. Account has API access enabled")
    print("  4. Try generating a fresh key pair on Kalshi dashboard")
