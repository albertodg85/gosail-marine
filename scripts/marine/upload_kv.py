#!/usr/bin/env python3
"""
Uploads the marine tiles to Cloudflare Workers KV (bulk write) under marine/v1/<tile>.
Each value expires after 48 h, so a job that stops running leaves nothing behind.

Env: CLOUDFLARE_API_TOKEN (the workflow passes secrets.CLOUDFLARE_KV_TOKEN: only Workers KV Storage: Edit), CLOUDFLARE_ACCOUNT_ID,
     MARINE_KV_NAMESPACE_ID.
Usage: upload_kv.py <tiles dir>
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

PREFIX = "marine/v1/"
TTL_S = 48 * 3600


def main() -> int:
    out = Path(sys.argv[1])
    # Values pasted into GitHub often carry a trailing space or newline: strip them.
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"].strip()
    namespace = os.environ["MARINE_KV_NAMESPACE_ID"].strip()
    token = os.environ["CLOUDFLARE_API_TOKEN"].strip()
    for name, value, size in (("CLOUDFLARE_ACCOUNT_ID", account, 32), ("MARINE_KV_NAMESPACE_ID", namespace, 32)):
        if len(value) != size or any(c not in "0123456789abcdef" for c in value):
            print(f"{name} does not look like a Cloudflare ID ({len(value)} characters)", file=sys.stderr)
            return 1
    pairs = [
        {
            "key": PREFIX + f.stem,
            "value": base64.b64encode(f.read_bytes()).decode(),
            "base64": True,
            "expiration_ttl": TTL_S,
        }
        for f in sorted(out.glob("*.bin"))
    ]
    pairs.append({"key": PREFIX + "index", "value": (out / "index.json").read_text(), "expiration_ttl": TTL_S})
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/storage/kv/namespaces/{namespace}/bulk"
    req = urllib.request.Request(
        url,
        data=json.dumps(pairs).encode(),
        method="PUT",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        print(f"KV upload failed: HTTP {e.code} {e.read().decode(errors='replace')[:500]}", file=sys.stderr)
        return 1
    if not body.get("success"):
        print(f"KV upload failed: {body.get('errors')}", file=sys.stderr)
        return 1
    print(f"Uploaded {len(pairs)} keys")
    return 0


if __name__ == "__main__":
    sys.exit(main())
