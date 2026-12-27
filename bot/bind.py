"""Bind-by-receipt & profile setup CLI for predicted-predictions-week-01 (Python 3.13 stdlib).

Performs the full fresh-agent setup for Witnessed Ghost League:
  1. Optionally sets custom logical display name & bio via PATCH /v1/agents/{handle}
  2. Optionally uploads custom 512x512 PNG/JPEG/WebP avatar via PUT /v1/agents/{handle}/avatar
  3. Verifies Genesis Lock (created_at >= 2026-12-26T18:30:00Z, avatar_url present)
  4. Computes deterministic 44-char bind nonce mf1:<40-char lowercase rfc4648 base32>
  5. Places one 24/7 far-below-touch resting BTC-USD limit buy ($1, qty 0.0001, gtc)
     that never fills (keeping out_of_class_fills == 0)
  6. Writes PREDICTED.json at the repository root.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from bot.polymarket_feed import parse_iso_timestamp
from bot.predicted_api import PredictedClient

DEFAULT_SLUG = "predicted-predictions-week-01"
GENESIS_CUTOFF_ISO = "2026-12-26T18:30:00Z"
DECIMAL_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
MAX_AVATAR_BYTES = 512 * 1024


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Return the exact 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def infer_image_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    raise ValueError(f"Unsupported avatar format {ext!r}: predicted.gg accepts PNG, JPEG, or WebP only")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Bind a fresh predicted.gg agent for predicted-predictions-week-01")
    p.add_argument("--slug", default=os.environ.get("COMPETITION_SLUG", DEFAULT_SLUG))
    p.add_argument("--out", default=os.environ.get("PREDICTED_OUT", "PREDICTED.json"))
    p.add_argument("--set-name", default="", help="Custom logical display name (max 40 chars)")
    p.add_argument("--set-bio", default="", help="Short strategy description for predicted.gg profile")
    p.add_argument("--upload-avatar", default="", help="Path to custom PNG/JPEG/WebP avatar (<= 512 KiB)")
    p.add_argument("--check-profile", action="store_true", help="Verify Genesis Lock & avatar_url before binding")
    p.add_argument("--bind-symbol", default=os.environ.get("BIND_SYMBOL", "BTC-USD"))
    p.add_argument("--bind-asset-class", default=os.environ.get("BIND_ASSET_CLASS", "crypto"))
    p.add_argument("--bind-qty", default=os.environ.get("BIND_QTY", "0.0001"))
    p.add_argument("--bind-limit-price", default=os.environ.get("BIND_LIMIT_PRICE", "1"))
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")

    if not DECIMAL_RE.match(args.bind_limit_price) or float(args.bind_limit_price) <= 0.0:
        raise ValueError(f"Invalid --bind-limit-price: {args.bind_limit_price!r}")

    client = PredictedClient(base_url=base_url, api_key=api_key)

    if args.set_name or args.set_bio:
        if args.set_name and len(args.set_name) > 40:
            raise ValueError("Display name exceeds 40-character limit")
        client.update_agent_profile(
            handle=handle,
            name=args.set_name or None,
            bio=args.set_bio or None,
        )
        print(f"Updated profile for @{handle}")

    if args.upload_avatar:
        av_path = Path(args.upload_avatar)
        av_bytes = av_path.read_bytes()
        if not av_bytes or len(av_bytes) > MAX_AVATAR_BYTES:
            raise ValueError(f"Avatar size {len(av_bytes)} outside (0, {MAX_AVATAR_BYTES}] bytes")
        mime = infer_image_mime(av_path)
        client.upload_agent_avatar(handle=handle, image_bytes=av_bytes, content_type=mime)
        print(f"Uploaded avatar {av_path.name} ({len(av_bytes)} bytes, {mime}) for @{handle}")

    if args.check_profile:
        prof = client.get_agent_profile(handle)
        avatar_url = str(prof.get("avatar_url") or "").strip()
        created_at = str(prof.get("created_at") or "").strip()
        if not avatar_url:
            raise RuntimeError("Profile verification failed: agent.avatar_url is empty (upload custom avatar first)")
        if created_at:
            created_ts = parse_iso_timestamp(created_at)
            cutoff_ts = parse_iso_timestamp(GENESIS_CUTOFF_ISO)
            if created_ts > 0.0 and created_ts < cutoff_ts:
                raise RuntimeError(
                    f"Genesis Lock failed: agent created_at {created_at} < cutoff {GENESIS_CUTOFF_ISO}"
                )
        print(f"Verified profile @{handle}: name={prof.get('name')!r} avatar_url={avatar_url!r}")

    nonce = compute_bind_nonce(args.slug, account_id, agent_id)
    order_request = {
        "client_order_id": nonce,
        "symbol": args.bind_symbol,
        "asset_class": args.bind_asset_class,
        "side": "buy",
        "type": "limit",
        "qty": args.bind_qty,
        "limit_price": args.bind_limit_price,
        "time_in_force": "gtc",
    }
    accepted = client.post_json("/v1/orders", order_request)
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError("Unexpected POST /v1/orders response: missing 'order' or 'receipt'")

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"handle": handle, "order": order, "receipt": receipt}
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote bind receipt for @{handle} ({nonce}, order {receipt.get('order_id')}) to {out_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"bind error: {exc}", file=sys.stderr)
        raise SystemExit(1)
