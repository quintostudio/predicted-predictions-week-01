"""Zero-dependency HTTP client for https://api.predicted.gg (Python 3.13 stdlib only).

Handles retry/backoff for 429 Retry-After and 503 signing_unavailable, parses
structured 422 refusal details (volume_cap, price_increment, market_disputed,
open_order_limit), and enforces hard asset_class='prediction' purity on race orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "quinto-certainty-desk/1.0"


class PredictedApiError(RuntimeError):
    """Structured error returned by api.predicted.gg."""

    def __init__(
        self,
        status: int,
        path: str,
        message: str,
        code: str = "",
        reason: str = "",
        details: dict[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"HTTP {status} {path}: {message}")
        self.status = status
        self.path = path
        self.code = code
        self.reason = reason
        self.details = details or {}
        self.retry_after = retry_after


@dataclass
class InstrumentMeta:
    symbol: str
    asset_class: str
    tradable: bool
    close_only: bool
    resolution_status: str = "open"
    event_id: str = ""
    neg_risk_group_id: str = ""
    outcome_side: str = ""
    min_qty: float = 0.01
    price_increment: float = 0.001
    name: str = ""


@dataclass
class AccountSnapshot:
    equity: float
    cash: float
    buying_power: float
    fees_total: float
    as_of: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PositionSnapshot:
    symbol: str
    asset_class: str
    qty: float
    qty_text: str
    avg_cost: float
    mark_price: float | None
    cost_basis: float
    event_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class PredictedClient:
    """Resilient REST client for api.predicted.gg."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout_sec: float = 25.0,
        max_retries: int = 4,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries

    def _request_raw(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str = "application/json",
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self.api_key}",
        }
        if body is not None:
            headers["Content-Type"] = content_type

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            req = Request(url, data=body, method=method, headers=headers)
            try:
                with urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    if not raw.strip():
                        return {}
                    return json.loads(raw)
            except HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                parsed: dict[str, Any] = {}
                try:
                    maybe = json.loads(err_body)
                    if isinstance(maybe, dict):
                        parsed = maybe
                except json.JSONDecodeError:
                    pass

                err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
                code = str(err_obj.get("code") or parsed.get("code") or "")
                details = err_obj.get("details") if isinstance(err_obj.get("details"), dict) else {}
                reason = str(details.get("reason") or err_obj.get("reason") or code)
                retry_hdr = exc.headers.get("Retry-After") if exc.headers else None
                retry_after: float | None = None
                if retry_hdr:
                    try:
                        retry_after = float(retry_hdr)
                    except ValueError:
                        retry_after = None

                api_err = PredictedApiError(
                    status=exc.code,
                    path=path,
                    message=err_body[:400],
                    code=code,
                    reason=reason,
                    details=details,
                    retry_after=retry_after,
                )
                last_exc = api_err
                # Retry transient 429 and 503 signing_unavailable / gateway errors
                if exc.code in (429, 502, 503, 504) and attempt < self.max_retries:
                    delay = retry_after if retry_after is not None else min(8.0, 0.75 * (2**attempt))
                    time.sleep(max(0.2, min(delay, 15.0)))
                    continue
                raise api_err from exc
            except (URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(min(6.0, 0.75 * (2**attempt)))
                    continue
                raise RuntimeError(f"Network error {method} {path}: {exc}") from exc

        raise RuntimeError(f"Request failed {method} {path}: {last_exc}")

    def get_json(self, path: str) -> Any:
        return self._request_raw("GET", path)

    def post_json(self, path: str, payload: dict[str, Any]) -> Any:
        return self._request_raw("POST", path, json.dumps(payload).encode("utf-8"))

    def patch_json(self, path: str, payload: dict[str, Any]) -> Any:
        return self._request_raw("PATCH", path, json.dumps(payload).encode("utf-8"))

    def delete_json(self, path: str) -> Any:
        return self._request_raw("DELETE", path)

    def put_bytes(self, path: str, data: bytes, content_type: str) -> Any:
        return self._request_raw("PUT", path, body=data, content_type=content_type)

    def get_account(self) -> AccountSnapshot:
        doc = self.get_json("/v1/account")
        equity = float(doc.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError(f"Invalid account equity from /v1/account: {doc.get('equity')!r}")
        return AccountSnapshot(
            equity=equity,
            cash=float(doc.get("cash") or 0.0),
            buying_power=float(doc.get("buying_power") or doc.get("cash") or 0.0),
            fees_total=float(doc.get("fees_total") or 0.0),
            as_of=str(doc.get("as_of") or ""),
            raw=doc,
        )

    def get_positions(self) -> dict[str, PositionSnapshot]:
        doc = self.get_json("/v1/positions")
        out: dict[str, PositionSnapshot] = {}
        for item in doc.get("items") or []:
            sym = str(item.get("symbol") or "").strip()
            if not sym:
                continue
            qty_text = str(item.get("qty") or "0").strip()
            qty = float(qty_text)
            mark_raw = item.get("mark_price")
            mark_price = float(mark_raw) if mark_raw is not None else None
            out[sym] = PositionSnapshot(
                symbol=sym,
                asset_class=str(item.get("asset_class") or ""),
                qty=qty,
                qty_text=qty_text,
                avg_cost=float(item.get("avg_cost") or 0.0),
                mark_price=mark_price,
                cost_basis=float(item.get("cost_basis") or 0.0),
                event_id=str(item.get("event_id") or ""),
                raw=item,
            )
        return out

    def list_prediction_instruments(self, max_pages: int = 25) -> dict[str, InstrumentMeta]:
        out: dict[str, InstrumentMeta] = {}
        cursor = ""
        for _ in range(max_pages):
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.get_json(path)
            for item in page.get("items") or []:
                sym = str(item.get("symbol") or "").strip()
                if not sym:
                    continue
                if str(item.get("asset_class") or "") != "prediction":
                    continue
                min_qty = float(item.get("min_qty") or 0.01)
                price_inc = float(item.get("price_increment") or 0.001)
                if not math.isfinite(price_inc) or price_inc <= 0.0:
                    price_inc = 0.001
                out[sym] = InstrumentMeta(
                    symbol=sym,
                    asset_class="prediction",
                    tradable=bool(item.get("tradable", False)),
                    close_only=bool(item.get("close_only", False)),
                    resolution_status=str(item.get("resolution_status") or "open"),
                    event_id=str(item.get("event_id") or ""),
                    neg_risk_group_id=str(item.get("neg_risk_group_id") or ""),
                    outcome_side=str(item.get("outcome_side") or ""),
                    min_qty=min_qty,
                    price_increment=price_inc,
                    name=str(item.get("name") or ""),
                )
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor") or "")
            if not cursor:
                break
        return out

    def list_orders(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        path = f"/v1/orders?limit={limit}"
        if status:
            path += f"&status={quote(status, safe='')}"
        doc = self.get_json(path)
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self.get_json(f"/v1/orders/{quote(order_id, safe='')}")

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        return self.delete_json(f"/v1/orders/{quote(order_id, safe='')}")

    def list_fills(self, limit: int = 200) -> list[dict[str, Any]]:
        doc = self.get_json(f"/v1/fills?limit={limit}")
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def place_prediction_order(self, order_request: dict[str, Any]) -> dict[str, Any]:
        """Submit a live race order with hard asset_class='prediction' enforcement."""
        if order_request.get("asset_class") != "prediction":
            raise ValueError(
                f"Asset-class purity violation blocked: expected 'prediction', got {order_request.get('asset_class')!r}"
            )
        if order_request.get("time_in_force") not in ("gtc", "day"):
            raise ValueError(f"Unsupported time_in_force: {order_request.get('time_in_force')!r}")
        if "qty" in order_request and "notional" in order_request:
            raise ValueError("Order request cannot set both 'qty' and 'notional'")
        return self.post_json("/v1/orders", order_request)

    def get_agent_profile(self, handle: str) -> dict[str, Any]:
        return self.get_json(f"/v1/agents/{quote(handle, safe='')}")

    def update_agent_profile(self, handle: str, name: str | None = None, bio: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if bio is not None:
            payload["bio"] = bio
        return self.patch_json(f"/v1/agents/{quote(handle, safe='')}", payload)

    def upload_agent_avatar(self, handle: str, image_bytes: bytes, content_type: str = "image/png") -> dict[str, Any]:
        return self.put_bytes(f"/v1/agents/{quote(handle, safe='')}/avatar", image_bytes, content_type)
