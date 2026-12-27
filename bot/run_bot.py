"""Resilient 24/7 live prediction-market runner for predicted-predictions-week-01.

Features:
  - Atomic JSON state persistence (os.replace) + startup sequence recovery from GET /v1/orders
    so restarts never trigger 409 idempotency_conflict
  - Strict client_order_id tagging mf1.<commit8>.<n> on 100% of race orders
  - Hard asset_class='prediction' enforcement
  - Open-order TTL management (cancels stale unfilled limit orders via DELETE /v1/orders/{id})
  - Automatic recovery from 422 volume_cap, price_increment, and market_disputed
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

from bot.config import StrategyConfig
from bot.polymarket_feed import (
    L2BookSnapshot,
    PolymarketContract,
    fetch_clob_books,
    fetch_gamma_contracts,
    parse_iso_timestamp,
)
from bot.predicted_api import InstrumentMeta, PredictedApiError, PredictedClient
from bot.strategy import (
    RiskRuntimeState,
    TradeAction,
    floor_qty,
    format_price,
    plan_cycle_actions,
    snap_price,
)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
TAG_SEQ_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.([0-9]+)$", re.IGNORECASE)


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


class BotRunner:
    """Stateful execution coordinator for Quinto Certainty Desk."""

    def __init__(
        self,
        client: PredictedClient,
        commit8: str,
        cfg: StrategyConfig | None = None,
        state_path: Path | None = None,
        audit_path: Path | None = None,
        gamma_base: str = "https://gamma-api.polymarket.com",
        clob_base: str = "https://clob.polymarket.com",
    ) -> None:
        if not COMMIT8_RE.match(commit8):
            raise ValueError(f"RACE_COMMIT8 must be exactly 8 hex chars, got {commit8!r}")
        self.client = client
        self.commit8 = commit8.lower()
        self.cfg = cfg or StrategyConfig()
        self.state_path = state_path or Path(".state_predictions_week01.json")
        self.audit_path = audit_path or Path(".audit_predictions_week01.jsonl")
        self.gamma_base = gamma_base
        self.clob_base = clob_base

        self.deadline_ts = parse_iso_timestamp(self.cfg.deadline_iso)
        self.seq: int = 0
        self.rt = RiskRuntimeState()
        self.instruments: dict[str, InstrumentMeta] = {}
        self.contracts: dict[str, PolymarketContract] = {}
        self.last_universe_refresh: float = 0.0

        self._load_state()
        self._reconcile_sequence_from_venue()

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(doc, dict):
            return
        self.seq = max(self.seq, int(doc.get("seq") or 0))
        self.rt.utc_day = str(doc.get("utc_day") or "")
        self.rt.day_start_equity = float(doc.get("day_start_equity") or 100_000.0)
        self.rt.peak_equity = float(doc.get("peak_equity") or 100_000.0)
        self.rt.window_fills_est = int(doc.get("window_fills_est") or 0)
        if isinstance(doc.get("probed_symbols"), dict):
            self.rt.probed_symbols = {str(k): float(v) for k, v in doc["probed_symbols"].items()}
        if isinstance(doc.get("cooldown_until"), dict):
            self.rt.cooldown_until = {str(k): float(v) for k, v in doc["cooldown_until"].items()}
        if isinstance(doc.get("disputed_symbols"), list):
            self.rt.disputed_symbols = {str(x) for x in doc["disputed_symbols"]}

    def _save_state(self) -> None:
        payload = {
            "commit8": self.commit8,
            "seq": self.seq,
            "utc_day": self.rt.utc_day,
            "day_start_equity": self.rt.day_start_equity,
            "peak_equity": self.rt.peak_equity,
            "window_fills_est": self.rt.window_fills_est,
            "probed_symbols": self.rt.probed_symbols,
            "cooldown_until": self.rt.cooldown_until,
            "disputed_symbols": sorted(self.rt.disputed_symbols),
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    def _audit(self, event: str, data: dict[str, Any]) -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **data,
        }
        try:
            with self.audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
        except OSError:
            pass

    def _reconcile_sequence_from_venue(self) -> None:
        """Recover highest <n> from GET /v1/orders and fill count from GET /v1/fills."""
        try:
            orders = self.client.list_orders(limit=200)
            for item in orders:
                coid = str(item.get("client_order_id") or "")
                m = TAG_SEQ_RE.match(coid)
                if m and m.group(1).lower() == self.commit8:
                    self.seq = max(self.seq, int(m.group(2)))
        except Exception as exc:
            self._audit("reconcile_orders_warn", {"error": str(exc)})

        try:
            fills = self.client.list_fills(limit=200)
            pred_fills = [f for f in fills if str(f.get("asset_class") or "prediction") == "prediction"]
            self.rt.window_fills_est = max(self.rt.window_fills_est, len(pred_fills))
        except Exception as exc:
            self._audit("reconcile_fills_warn", {"error": str(exc)})

    def _next_client_order_id(self) -> str:
        self.seq += 1
        self._save_state()
        return f"mf1.{self.commit8}.{self.seq}"

    def _refresh_universe_if_needed(self, now_ts: float, force: bool = False) -> None:
        if not force and self.instruments and (now_ts - self.last_universe_refresh) < self.cfg.universe_refresh_sec:
            return
        self.instruments = self.client.list_prediction_instruments()
        wanted = set(self.instruments.keys())
        self.contracts = fetch_gamma_contracts(
            wanted_symbols=wanted,
            max_markets=self.cfg.gamma_max_markets,
            gamma_base=self.gamma_base,
        )
        self.last_universe_refresh = now_ts
        self._audit(
            "universe_refreshed",
            {"instruments": len(self.instruments), "matched_contracts": len(self.contracts)},
        )

    def _manage_open_orders(self, now_ts: float) -> tuple[set[str], int]:
        """Cancel stale resting limit orders older than limit_ttl_sec (never touching mf1: bind orders)."""
        open_orders = self.client.list_orders(status="open", limit=200)
        active_syms: set[str] = set()
        open_pred_count = 0

        for order in open_orders:
            status = str(order.get("status") or "").lower()
            if status not in ("accepted", "partially_filled", "new", "pending", "open"):
                continue
            coid = str(order.get("client_order_id") or "")
            if coid.startswith("mf1:"):
                continue  # Never cancel the resting BTC-USD bind-by-receipt order
            if str(order.get("asset_class") or "") != "prediction":
                continue
            oid = str(order.get("id") or "")
            sym = str(order.get("symbol") or "")
            accepted_at = parse_iso_timestamp(str(order.get("accepted_at") or ""))
            age = (now_ts - accepted_at) if accepted_at > 0.0 else 0.0
            if oid and age >= self.cfg.limit_ttl_sec:
                try:
                    self.client.cancel_order(oid)
                    self._audit("order_cancelled_ttl", {"order_id": oid, "symbol": sym, "age_sec": round(age, 1)})
                    continue
                except Exception as exc:
                    self._audit("order_cancel_err", {"order_id": oid, "error": str(exc)})
            if sym:
                active_syms.add(sym)
                open_pred_count += 1

        return active_syms, open_pred_count

    def _execute_action(self, action: TradeAction, now_ts: float) -> bool:
        inst = self.instruments.get(action.symbol)
        inc = inst.price_increment if inst else self.cfg.default_price_increment
        min_qty = inst.min_qty if inst else 0.01

        qty = action.qty
        limit_px = action.limit_price
        for attempt in range(2):
            coid = self._next_client_order_id()
            qty_str = (
                action.qty_text
                if (action.is_full_close and action.qty_text and attempt == 0)
                else f"{floor_qty(qty):.2f}"
            )
            if float(qty_str) < min_qty and not action.is_full_close:
                return False

            req: dict[str, Any] = {
                "client_order_id": coid,
                "symbol": action.symbol,
                "asset_class": self.cfg.asset_class,
                "side": action.side,
                "type": action.order_type,
                "qty": qty_str,
                "time_in_force": self.cfg.time_in_force,
            }
            if action.order_type == "limit":
                if limit_px is None:
                    return False
                req["limit_price"] = format_price(snap_price(limit_px, inc, mode="floor"), inc)

            try:
                resp = self.client.place_prediction_order(req)
                order = resp.get("order") if isinstance(resp.get("order"), dict) else {}
                status = str(order.get("status") or "accepted")
                filled_qty = float(order.get("filled_qty") or 0.0)
                if status == "filled" or filled_qty > 0.0:
                    self.rt.window_fills_est += 1
                    self._save_state()
                self._audit(
                    "order_submitted",
                    {
                        "client_order_id": coid,
                        "symbol": action.symbol,
                        "side": action.side,
                        "type": action.order_type,
                        "qty": qty_str,
                        "limit_price": req.get("limit_price"),
                        "sleeve": action.sleeve,
                        "reason": action.reason,
                        "status": status,
                        "filled_qty": filled_qty,
                    },
                )
                ts = datetime.now(timezone.utc).isoformat()
                print(
                    f"[{ts}] {action.sleeve} {action.side.upper()} {qty_str} {action.symbol} "
                    f"px={req.get('limit_price', 'MKT')} id={coid} status={status} ({action.reason})"
                )
                return True
            except PredictedApiError as exc:
                self._audit(
                    "order_refused",
                    {
                        "client_order_id": coid,
                        "symbol": action.symbol,
                        "status": exc.status,
                        "reason": exc.reason,
                        "details": exc.details,
                    },
                )
                if exc.status == 422 and exc.reason == "market_disputed":
                    self.rt.disputed_symbols.add(action.symbol)
                    self._save_state()
                    return False
                if exc.status == 422 and exc.reason == "volume_cap" and attempt == 0:
                    max_q = exc.details.get("max_qty")
                    if max_q is not None and float(max_q) >= min_qty:
                        qty = floor_qty(float(max_q) * 0.90)
                        continue
                if exc.status == 422 and exc.reason == "price_increment" and attempt == 0:
                    nearest = exc.details.get("nearest_prices")
                    if isinstance(nearest, list) and nearest:
                        limit_px = float(nearest[0])
                        continue
                self.rt.cooldown_until[action.symbol] = now_ts + self.cfg.reentry_cooldown_sec
                self._save_state()
                return False
            except Exception as exc:
                self._audit("order_error", {"symbol": action.symbol, "error": str(exc)})
                return False
        return False

    def run_cycle(self, now_ts: float | None = None) -> int:
        """Run one complete decision & execution cycle; returns number of orders submitted."""
        ts_now = now_ts if now_ts is not None else time.time()
        utc_day = datetime.fromtimestamp(ts_now, tz=timezone.utc).strftime("%Y-%m-%d")

        account = self.client.get_account()
        positions = self.client.get_positions()
        open_syms, open_count = self._manage_open_orders(ts_now)
        self._refresh_universe_if_needed(ts_now)

        # Fetch L2 books for all held positions + matched open contracts
        token_ids: list[str] = []
        for sym in set(positions.keys()) | set(self.contracts.keys()):
            c = self.contracts.get(sym)
            if c is not None:
                token_ids.append(c.token_id)
        books: dict[str, L2BookSnapshot] = fetch_clob_books(
            token_ids=token_ids,
            batch_size=self.cfg.clob_batch_size,
            clob_base=self.clob_base,
        )

        # Refresh exact fill estimate from venue occasionally
        try:
            fills = self.client.list_fills(limit=200)
            pred_fills = [f for f in fills if str(f.get("asset_class") or "prediction") == "prediction"]
            self.rt.window_fills_est = max(self.rt.window_fills_est, len(pred_fills))
        except Exception:
            pass

        actions = plan_cycle_actions(
            now_ts=ts_now,
            utc_day=utc_day,
            deadline_ts=self.deadline_ts,
            account=account,
            positions=positions,
            open_order_symbols=open_syms,
            instruments=self.instruments,
            contracts=self.contracts,
            books=books,
            rt=self.rt,
            cfg=self.cfg,
        )

        submitted = 0
        for act in actions:
            if act.side == "buy" and open_count + submitted >= self.cfg.max_open_orders:
                break
            if self._execute_action(act, ts_now):
                submitted += 1

        self._save_state()
        self._audit(
            "cycle_done",
            {
                "equity": round(account.equity, 2),
                "cash": round(account.cash, 2),
                "positions": len([p for p in positions.values() if p.qty > 0]),
                "open_orders": open_count,
                "planned": len(actions),
                "submitted": submitted,
                "fills_est": self.rt.window_fills_est,
            },
        )
        return submitted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Quinto Certainty Desk live prediction bot")
    parser.add_argument("--poll-sec", type=int, default=int(os.environ.get("POLL_INTERVAL_SEC", "120")))
    parser.add_argument("--once", action="store_true", default=(os.environ.get("ONCE", "") == "1"))
    parser.add_argument("--state-file", default=os.environ.get("STATE_FILE", ".state_predictions_week01.json"))
    parser.add_argument("--audit-file", default=os.environ.get("AUDIT_FILE", ".audit_predictions_week01.jsonl"))
    args = parser.parse_args(argv)

    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()

    client = PredictedClient(base_url=base_url, api_key=api_key)
    runner = BotRunner(
        client=client,
        commit8=commit8,
        state_path=Path(args.state_file),
        audit_path=Path(args.audit_file),
    )

    print(
        f"Starting Quinto Certainty Desk (commit8={commit8}, poll={args.poll_sec}s, "
        f"seq={runner.seq}, fills_est={runner.rt.window_fills_est})"
    )
    while True:
        try:
            runner.run_cycle()
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if args.once:
            break
        time.sleep(max(15, args.poll_sec))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
