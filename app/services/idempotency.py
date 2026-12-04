import hashlib
import json
from collections.abc import Iterable


def hash_request(lines: Iterable[tuple[int, int]]) -> str:
    """Fingerprint of what an order request asks for: (product id, quantity) pairs.

    The pairs are sorted, so the same items in another order are the same request. This is
    what separates "the client retried" from "the client reused a key for something else"."""
    canonical = json.dumps(sorted(lines), separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
