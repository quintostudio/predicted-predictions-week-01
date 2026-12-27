"""Live Polymarket Gamma & CLOB L2 order-book feed (Python 3.13 stdlib only, zero API key).

Maps predicted.gg `<MARKET>_YES.POLYMARKET` and `<MARKET>_NO.POLYMARKET` symbols to
live Polymarket token IDs, fetches full L2 order books, and computes exact depth-aware
VWAP entry/exit prices so the bot never walks a thin order book.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any
from urllib.request import Request, urlopen

USER_AGENT = "quinto-certainty-desk/1.0"
GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"


@dataclass
class PolymarketContract:
    symbol: str
    slug: str
    side: str          # "YES" or "NO"
    token_id: str
    pair_symbol: str   # complementary side symbol on predicted.gg
    pair_token_id: str
    question: str
    volume_24h: float
    liquidity: float
    ends_at_ts: float
    end_date_iso: str
    gamma_price: float


@dataclass
class L2BookSnapshot:
    token_id: str
    bids: list[tuple[float, float]] = field(default_factory=list)  # sorted price DESC
    asks: list[tuple[float, float]] = field(default_factory=list)  # sorted price ASC

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return 0.5 * (self.best_bid + self.best_ask)

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return max(0.0, self.best_ask - self.best_bid)

    def ask_depth_usd_within(self, max_price: float) -> float:
        total = 0.0
        for px, sz in self.asks:
            if px <= max_price + 1e-12:
                total += px * sz
            else:
                break
        return total

    def bid_depth_usd_within(self, min_price: float) -> float:
        total = 0.0
        for px, sz in self.bids:
            if px >= min_price - 1e-12:
                total += px * sz
            else:
                break
        return total

    def order_book_imbalance(self, band: float = 0.015) -> float:
        if self.best_bid is None or self.best_ask is None:
            return 0.0
        bd = self.bid_depth_usd_within(max(0.001, self.best_bid - band))
        ad = self.ask_depth_usd_within(min(0.999, self.best_ask + band))
        denom = bd + ad
        return (bd - ad) / denom if denom > 0.0 else 0.0

    def simulate_buy_vwap(self, target_notional_usd: float, max_price: float = 0.999) -> tuple[float | None, float, float]:
        """Walk the ask book up to max_price for target_notional_usd.

        Returns (vwap_price, fillable_notional_usd, fillable_qty).
        """
        if not self.asks or target_notional_usd <= 0.0:
            return None, 0.0, 0.0
        remaining_usd = target_notional_usd
        filled_usd = 0.0
        filled_qty = 0.0
        for px, sz in self.asks:
            if px > max_price + 1e-12 or px <= 0.0 or sz <= 0.0:
                break
            level_usd = px * sz
            take_usd = min(remaining_usd, level_usd)
            take_qty = take_usd / px
            filled_usd += take_usd
            filled_qty += take_qty
            remaining_usd -= take_usd
            if remaining_usd <= 1e-6:
                break
        if filled_qty <= 0.0:
            return None, 0.0, 0.0
        return filled_usd / filled_qty, filled_usd, filled_qty


def contract_symbol(slug: str, side: str, token_id: str) -> str:
    """Derive exact predicted.gg symbol for a Polymarket YES/NO contract.

    Matches predicted.gg's canonical 64-char symbol rule (uppercase alphanumeric +
    8-hex SHA-256 suffix on `name:token` when truncated).
    """
    side_up = side.upper()
    suffix = f"_{side_up}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token_id}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def _http_json(url: str, payload: Any = None, timeout_sec: float = 20.0) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = Request(url, data=data, headers=headers)
    with urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_iso_timestamp(raw: str | None) -> float:
    if not raw:
        return 0.0
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def fetch_gamma_contracts(
    wanted_symbols: set[str] | None = None,
    max_markets: int = 600,
    gamma_base: str = GAMMA_BASE,
) -> dict[str, PolymarketContract]:
    """Fetch top active Polymarket markets ordered by 24h volume (both YES and NO sides)."""
    found: dict[str, PolymarketContract] = {}
    for offset in range(0, max_markets, 100):
        url = (
            f"{gamma_base.rstrip('/')}/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
        )
        markets = _http_json(url)
        if not isinstance(markets, list) or not markets:
            break
        for market in markets:
            slug = str(market.get("slug") or "").strip()
            if not slug:
                continue
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):
                try:
                    tokens = json.loads(tokens)
                except json.JSONDecodeError:
                    continue
            if not isinstance(tokens, list) or len(tokens) != 2:
                continue

            prices_raw = market.get("outcomePrices") or []
            if isinstance(prices_raw, str):
                try:
                    prices_raw = json.loads(prices_raw)
                except json.JSONDecodeError:
                    prices_raw = []
            p_yes = float(prices_raw[0]) if len(prices_raw) >= 2 else 0.5
            p_no = float(prices_raw[1]) if len(prices_raw) >= 2 else (1.0 - p_yes)

            end_iso = str(market.get("endDate") or "")
            ends_at = parse_iso_timestamp(end_iso)
            vol24 = float(market.get("volume24hr") or 0.0)
            liq = float(market.get("liquidity") or 0.0)
            question = str(market.get("question") or "")

            sym_yes = contract_symbol(slug, "YES", str(tokens[0]))
            sym_no = contract_symbol(slug, "NO", str(tokens[1]))

            sides = [
                (sym_yes, "YES", str(tokens[0]), sym_no, str(tokens[1]), p_yes),
                (sym_no, "NO", str(tokens[1]), sym_yes, str(tokens[0]), p_no),
            ]
            for sym, side, tid, pair_sym, pair_tid, gp in sides:
                if wanted_symbols is not None and sym not in wanted_symbols:
                    continue
                if not math.isfinite(gp):
                    gp = 0.5
                found[sym] = PolymarketContract(
                    symbol=sym,
                    slug=slug,
                    side=side,
                    token_id=tid,
                    pair_symbol=pair_sym,
                    pair_token_id=pair_tid,
                    question=question,
                    volume_24h=vol24,
                    liquidity=liq,
                    ends_at_ts=ends_at,
                    end_date_iso=end_iso,
                    gamma_price=gp,
                )
        if len(markets) < 100:
            break
        if wanted_symbols is not None and len(found) >= len(wanted_symbols):
            break
    return found


def fetch_clob_books(
    token_ids: list[str],
    batch_size: int = 80,
    clob_base: str = CLOB_BASE,
) -> dict[str, L2BookSnapshot]:
    """Batch-fetch full L2 order books from Polymarket CLOB."""
    unique_ids = list(dict.fromkeys(t for t in token_ids if t))
    if not unique_ids:
        return {}
    out: dict[str, L2BookSnapshot] = {}
    url = f"{clob_base.rstrip('/')}/books"
    for idx in range(0, len(unique_ids), max(1, batch_size)):
        chunk = unique_ids[idx : idx + max(1, batch_size)]
        payload = [{"token_id": tid} for tid in chunk]
        docs = _http_json(url, payload=payload)
        if not isinstance(docs, list):
            continue
        for doc in docs:
            asset_id = str(doc.get("asset_id") or "")
            if not asset_id:
                continue
            bids: list[tuple[float, float]] = []
            asks: list[tuple[float, float]] = []
            for lvl in doc.get("bids") or []:
                px = float(lvl.get("price") or 0.0)
                sz = float(lvl.get("size") or 0.0)
                if math.isfinite(px) and math.isfinite(sz) and 0.0 < px < 1.0 and sz > 0.0:
                    bids.append((px, sz))
            for lvl in doc.get("asks") or []:
                px = float(lvl.get("price") or 0.0)
                sz = float(lvl.get("size") or 0.0)
                if math.isfinite(px) and math.isfinite(sz) and 0.0 < px < 1.0 and sz > 0.0:
                    asks.append((px, sz))
            bids.sort(key=lambda x: x[0], reverse=True)
            asks.sort(key=lambda x: x[0])
            out[asset_id] = L2BookSnapshot(token_id=asset_id, bids=bids, asks=asks)
    return out
