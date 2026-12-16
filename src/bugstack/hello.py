"""The startup hello: one canary when the SDK starts.

Bugstack's setup waits on "Prove it works" until it has heard from the app.
Without this, a fresh deploy says nothing until a real error happens, which
can take days. The hello is a canary: Bugstack's ingest checks the key,
stamps a heartbeat for the key's project and stops, so it never becomes an
incident or starts a fix.

The service id is a short hash of the API key, so two projects in one
organization never overwrite each other's hello, and the key itself is not
sent anywhere it isn't already (the request header).
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

CANARY_NAME = "BugstackCanary"
CANARY_FLAG = "bugstackCanary"


def hello_service(api_key: str) -> str:
    return "hello-" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def hello_payload(api_key: str) -> dict[str, Any]:
    return {
        "error": {
            "id": "bugstack-hello",
            "name": CANARY_NAME,
            "message": "Bugstack SDK started",
            "route": "/bugstack/hello",
            "method": "GET",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "metadata": {CANARY_FLAG: True, "service": hello_service(api_key), "sdk": "python"},
        }
    }
