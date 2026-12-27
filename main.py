"""Offline sandbox entrypoint for predicted-predictions-week-01 (Python 3.13, stdlib only).

Runs inside the network-isolated make.fun grading container with env_secrets: false.
Validates PREDICTED.json structural integrity and copies it byte-for-byte from
MAKEFUN_BOT_DIR/PREDICTED.json to MAKEFUN_OUTPUT_DIR/PREDICTED.json.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys

MAX_BIND_BYTES = 16_384
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def validate_bind_bytes(raw: bytes) -> None:
    """Verify PREDICTED.json meets make.fun bind-by-receipt invariants."""
    if not raw or len(raw) > MAX_BIND_BYTES:
        raise ValueError(f"PREDICTED.json size {len(raw)} outside (0, {MAX_BIND_BYTES}]")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"PREDICTED.json is not valid UTF-8 JSON: {exc}") from exc

    if not isinstance(doc, dict):
        raise ValueError("PREDICTED.json root must be a JSON object")

    order = doc.get("order")
    receipt = doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise ValueError("PREDICTED.json must include 'order' and 'receipt' objects")

    handle = str(doc.get("handle") or "").strip()
    agent_id = str(receipt.get("agent_id") or order.get("agent_id") or "").strip()
    if not handle and not agent_id:
        raise ValueError("PREDICTED.json must identify an agent via 'handle' or 'receipt.agent_id'")

    coid_order = str(order.get("client_order_id") or "")
    coid_receipt = str(receipt.get("client_order_id") or "")
    if not NONCE_RE.match(coid_order):
        raise ValueError(f"order.client_order_id does not match bind nonce format: {coid_order!r}")
    if coid_receipt and coid_receipt != coid_order:
        raise ValueError("receipt.client_order_id does not match order.client_order_id")

    sig = str(receipt.get("signature") or "").strip()
    if not sig:
        raise ValueError("receipt.signature must be non-empty")
    if os.environ.get("ALLOW_PLACEHOLDER_BIND", "0") != "1" and sig == "<PLACEHOLDER_SIGNATURE>":
        raise ValueError("PREDICTED.json still contains placeholder signature")


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"

    try:
        raw = src.read_bytes()
    except OSError as exc:
        print(f"Failed to read {src}: {exc}", file=sys.stderr)
        return 1

    try:
        validate_bind_bytes(raw)
    except ValueError as exc:
        print(f"Invalid PREDICTED.json: {exc}", file=sys.stderr)
        return 1

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(raw)
    except OSError as exc:
        print(f"Failed to write {dst}: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
