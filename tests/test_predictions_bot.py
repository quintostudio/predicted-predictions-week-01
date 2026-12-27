"""Unit and E2E mock-exchange tests for Quinto Certainty Desk (predicted-predictions-week-01)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from bot.bind import compute_bind_nonce, main as bind_main
from bot.clusters import classify_topic_cluster, is_excluded_market
from bot.config import StrategyConfig
from bot.make_avatar import render_avatar_png
from bot.polymarket_feed import L2BookSnapshot, PolymarketContract, contract_symbol, parse_iso_timestamp
from bot.predicted_api import AccountSnapshot, InstrumentMeta, PositionSnapshot, PredictedClient
from bot.run_bot import BotRunner
from bot.strategy import (
    RiskRuntimeState,
    compute_crra_carry_edge,
    compute_mppm,
    find_pair_lock_opportunities,
    plan_cycle_actions,
    score_carry_candidates,
    snap_price,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestSandboxAndBind(unittest.TestCase):
    def test_bind_nonce_deterministic_format(self) -> None:
        nonce1 = compute_bind_nonce("predicted-predictions-week-01", "acct_123", "agt_abc")
        nonce2 = compute_bind_nonce("predicted-predictions-week-01", "acct_123", "agt_abc")
        self.assertEqual(nonce1, nonce2)
        self.assertRegex(nonce1, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce1), 44)

    def test_main_py_byte_identical_and_rejects_bad_bind(self) -> None:
        valid_nonce = compute_bind_nonce("predicted-predictions-week-01", "acct_1", "agt_1")
        good_doc = {
            "handle": "quinto-certainty-desk",
            "order": {
                "id": "ord_0123456789abcdefghij123456",
                "client_order_id": valid_nonce,
                "agent_id": "agt_0123456789abcdefghij123456",
                "symbol": "BTC-USD",
                "asset_class": "crypto",
            },
            "receipt": {
                "agent_id": "agt_0123456789abcdefghij123456",
                "order_id": "ord_0123456789abcdefghij123456",
                "client_order_id": valid_nonce,
                "signature": "sig_valid_ed25519_hex",
            },
        }
        with tempfile.TemporaryDirectory() as td:
            bot_dir = Path(td) / "bot"
            out1 = Path(td) / "out1"
            out2 = Path(td) / "out2"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_text(json.dumps(good_doc, indent=2) + "\n", encoding="utf-8")

            env1 = {**os.environ, "MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out1)}
            env2 = {**os.environ, "MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out2)}
            r1 = subprocess.run([sys.executable, "-P", "-s", str(REPO_ROOT / "main.py")], env=env1, capture_output=True)
            r2 = subprocess.run([sys.executable, "-P", "-s", str(REPO_ROOT / "main.py")], env=env2, capture_output=True)
            self.assertEqual(r1.returncode, 0, r1.stderr.decode())
            self.assertEqual(r2.returncode, 0, r2.stderr.decode())
            self.assertEqual((out1 / "PREDICTED.json").read_bytes(), (out2 / "PREDICTED.json").read_bytes())

            # Bad cases must exit non-zero
            bad_cases = [
                b"{not-json",
                json.dumps({**good_doc, "receipt": {**good_doc["receipt"], "signature": "<PLACEHOLDER_SIGNATURE>"}}).encode(),
                json.dumps({**good_doc, "order": {**good_doc["order"], "client_order_id": "bad_nonce"}}).encode(),
                json.dumps({"handle": "x", "order": {}}).encode(),
            ]
            for idx, payload in enumerate(bad_cases):
                (bot_dir / "PREDICTED.json").write_bytes(payload)
                rb = subprocess.run([sys.executable, "-P", "-s", str(REPO_ROOT / "main.py")], env=env1, capture_output=True)
                self.assertNotEqual(rb.returncode, 0, f"bad case {idx} should fail")

    def test_avatar_png_valid_and_under_limit(self) -> None:
        png = render_avatar_png(512)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertLessEqual(len(png), 512 * 1024)
        self.assertGreater(len(png), 2000)


class TestMicrostructureAndStrategy(unittest.TestCase):
    def test_contract_symbol_truncation_matches_spec(self) -> None:
        short_sym = contract_symbol("will-satoshi-move-any-bitcoin-in-2026", "NO", "12345")
        self.assertEqual(short_sym, "WILL_SATOSHI_MOVE_ANY_BITCOIN_IN_2026_NO.POLYMARKET")
        self.assertLessEqual(len(short_sym), 64)

        long_slug = "will-the-united-states-federal-reserve-cut-interest-rates-before-december-31-2026"
        long_sym = contract_symbol(long_slug, "YES", "987654321")
        self.assertTrue(long_sym.endswith("_YES.POLYMARKET"))
        self.assertLessEqual(len(long_sym), 64)

    def test_l2_vwap_catches_thin_top_of_book(self) -> None:
        # Mimics real live Cuba book: 5 shares at 0.950, then 5000 shares at 0.985
        book = L2BookSnapshot(
            token_id="tok1",
            bids=[(0.947, 1000.0)],
            asks=[(0.950, 5.0), (0.985, 5000.0)],
        )
        vwap, filled_usd, _ = book.simulate_buy_vwap(1000.0, max_price=0.954)
        self.assertIsNotNone(vwap)
        self.assertLess(filled_usd, 10.0)  # Thin book correctly rejected for $1000 order

        vwap_full, filled_full, _ = book.simulate_buy_vwap(1000.0, max_price=0.990)
        self.assertIsNotNone(vwap_full)
        self.assertGreater(vwap_full, 0.984)

    def test_sports_exclusion_and_clustering(self) -> None:
        self.assertTrue(is_excluded_market("nfl-was-min-2026-12-27", "Commanders vs Vikings"))
        self.assertTrue(is_excluded_market("epl-cry-ars-2026-12-27-cry", "Crystal Palace vs Arsenal"))
        self.assertFalse(is_excluded_market("will-satoshi-move-any-bitcoin-in-2026", "Will Satoshi move BTC?"))
        self.assertEqual(classify_topic_cluster("will-the-us-invade-cuba-in-2026"), "cuba_latam")
        self.assertEqual(classify_topic_cluster("cuban-regime-falls-in-2026"), "cuba_latam")
        self.assertEqual(classify_topic_cluster("will-bitcoin-dip-to-35000-by-december-31-2026"), "btc_crypto")

    def test_pair_lock_detection(self) -> None:
        cfg = StrategyConfig()
        now = parse_iso_timestamp("2026-12-27T10:00:00Z")
        deadline = parse_iso_timestamp(cfg.deadline_iso)
        end_ts = parse_iso_timestamp("2026-12-31T23:59:00Z")

        s_y = contract_symbol("pair-test-event", "YES", "ty")
        s_n = contract_symbol("pair-test-event", "NO", "tn")
        instruments = {
            s_y: InstrumentMeta(s_y, "prediction", True, False, "open", "ev1", "", "yes", 0.01, 0.001),
            s_n: InstrumentMeta(s_n, "prediction", True, False, "open", "ev1", "", "no", 0.01, 0.001),
        }
        contracts = {
            s_y: PolymarketContract(s_y, "pair-test-event", "YES", "ty", s_n, "tn", "Test?", 50000, 10000, end_ts, "2026-12-31T23:59:00Z", 0.48),
            s_n: PolymarketContract(s_n, "pair-test-event", "NO", "tn", s_y, "ty", "Test?", 50000, 10000, end_ts, "2026-12-31T23:59:00Z", 0.49),
        }
        books = {
            "ty": L2BookSnapshot("ty", bids=[(0.47, 5000.0)], asks=[(0.48, 8000.0)]),
            "tn": L2BookSnapshot("tn", bids=[(0.48, 5000.0)], asks=[(0.49, 8000.0)]),
        }
        opps = find_pair_lock_opportunities(now, deadline, 100_000.0, instruments, contracts, books, cfg)
        self.assertEqual(len(opps), 1)
        self.assertLessEqual(opps[0][2] + opps[0][3], 0.985)

    def test_mppm_and_crra_math(self) -> None:
        steady = [0.003] * 8
        wild = [0.05, -0.04, 0.04, -0.03, 0.03, -0.02, 0.02, -0.02]
        m_steady = compute_mppm(steady, gamma=10.0)
        m_wild = compute_mppm(wild, gamma=10.0)
        self.assertGreater(m_steady, 0.9)
        self.assertGreater(m_steady, m_wild)
        self.assertEqual(compute_mppm([-1.0]), -100.0)

        net_y, crra_d = compute_crra_carry_edge(0.960, 0.959, 96.0, 0.03, StrategyConfig())
        self.assertGreater(net_y, 0.03)
        self.assertGreater(crra_d, 0.0)

    def test_snap_price_bounds(self) -> None:
        self.assertEqual(snap_price(0.9547, 0.001, "floor"), 0.954)
        self.assertEqual(snap_price(0.9999, 0.001, "ceil"), 0.999)
        self.assertEqual(snap_price(0.0001, 0.001, "floor"), 0.001)


class _MockExchangeState:
    def __init__(self) -> None:
        self.cash = 100_000.0
        self.positions: dict[str, dict] = {}
        self.orders: list[dict] = []
        self.fills: list[dict] = []
        self.instruments: list[dict] = []
        self.gamma_markets: list[dict] = []
        self.clob_books: dict[str, dict] = {}
        self.profile = {
            "handle": "quinto-certainty-desk",
            "name": "",
            "bio": "",
            "avatar_url": "",
            "created_at": "2026-12-27T01:40:00Z",
        }
        self.inject_429_once = True
        self.inject_503_once = True
        self.inject_vol_cap_once = True
        self.inject_disputed_symbol = ""
        self.order_seq = 0
        self.out_of_class_fills = 0

    def equity(self) -> float:
        mtm = 0.0
        for sym, pos in self.positions.items():
            mtm += pos["qty"] * pos["mark_price"]
        return self.cash + mtm


class TestE2EMockRace(unittest.TestCase):
    def test_full_e2e_bind_and_multi_day_race_with_faults(self) -> None:
        st = _MockExchangeState()
        # Build 12 uncorrelated mock prediction markets across distinct clusters
        specs = [
            ("clarity-act-signed-2026", "NO", 0.962, "2027-01-01T05:00:00Z"),
            ("satoshi-move-btc-2026", "NO", 0.974, "2027-01-01T04:59:00Z"),
            ("russia-ukraine-ceasefire-2026", "NO", 0.968, "2027-01-01T04:59:00Z"),
            ("maduro-leader-venezuela-2026", "YES", 0.971, "2027-01-01T04:59:00Z"),
            ("jensen-huang-resign-2026", "NO", 0.976, "2027-01-01T04:59:00Z"),
            ("us-invade-iran-2026", "NO", 0.972, "2027-01-01T04:59:00Z"),
            ("cuban-regime-falls-2026", "NO", 0.958, "2027-01-01T04:59:00Z"),
            ("hasina-return-bangladesh-2026", "NO", 0.952, "2027-01-01T04:59:00Z"),
            ("fed-emergency-cut-dec-2026", "NO", 0.975, "2027-01-01T05:00:00Z"),
            ("anthropic-best-ai-2026", "NO", 0.965, "2027-01-01T04:59:00Z"),
            ("nfl-dal-nyg-2026-12-28", "YES", 0.940, "2026-12-29T04:00:00Z"),  # must be excluded!
            ("disputed-test-event-2026", "NO", 0.960, "2027-01-01T04:59:00Z"),
        ]
        for idx, (slug, fav_side, ask_px, end_iso) in enumerate(specs):
            ty = f"tok_y_{idx}"
            tn = f"tok_n_{idx}"
            sy = contract_symbol(slug, "YES", ty)
            sn = contract_symbol(slug, "NO", tn)
            if slug == "disputed-test-event-2026":
                st.inject_disputed_symbol = sn
            st.instruments.append(
                {
                    "symbol": sy,
                    "asset_class": "prediction",
                    "tradable": True,
                    "close_only": False,
                    "resolution_status": "open",
                    "event_id": f"ev_{idx}",
                    "min_qty": "0.01",
                    "price_increment": "0.001",
                }
            )
            st.instruments.append(
                {
                    "symbol": sn,
                    "asset_class": "prediction",
                    "tradable": True,
                    "close_only": False,
                    "resolution_status": "open",
                    "event_id": f"ev_{idx}",
                    "min_qty": "0.01",
                    "price_increment": "0.001",
                }
            )
            p_y = ask_px if fav_side == "YES" else round(1.0 - ask_px, 4)
            p_n = ask_px if fav_side == "NO" else round(1.0 - ask_px, 4)
            st.gamma_markets.append(
                {
                    "slug": slug,
                    "question": f"Mock question {slug}?",
                    "clobTokenIds": [ty, tn],
                    "outcomePrices": [str(p_y), str(p_n)],
                    "endDate": end_iso,
                    "volume24hr": 150_000,
                    "liquidity": 80_000,
                }
            )
            fav_tok = ty if fav_side == "YES" else tn
            oth_tok = tn if fav_side == "YES" else ty
            st.clob_books[fav_tok] = {
                "asset_id": fav_tok,
                "bids": [{"price": f"{ask_px - 0.002:.3f}", "size": "25000"}],
                "asks": [{"price": f"{ask_px:.3f}", "size": "25000"}],
            }
            st.clob_books[oth_tok] = {
                "asset_id": oth_tok,
                "bids": [{"price": f"{max(0.005, 1.0 - ask_px - 0.002):.3f}", "size": "25000"}],
                "asks": [{"price": f"{max(0.01, 1.0 - ask_px + 0.002):.3f}", "size": "25000"}],
            }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:
                return

            def _send(self, code: int, obj: object, extra_headers: dict[str, str] | None = None) -> None:
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path.startswith("/markets"):
                    self._send(200, st.gamma_markets)
                elif self.path == "/v1/account":
                    self._send(
                        200,
                        {
                            "equity": f"{st.equity():.4f}",
                            "cash": f"{st.cash:.4f}",
                            "buying_power": f"{st.cash:.4f}",
                            "fees_total": "0",
                        },
                    )
                elif self.path == "/v1/positions":
                    items = [
                        {
                            "symbol": sym,
                            "asset_class": "prediction",
                            "qty": f"{p['qty']:.2f}",
                            "avg_cost": f"{p['avg_cost']:.4f}",
                            "mark_price": f"{p['mark_price']:.4f}",
                            "cost_basis": f"{p['qty'] * p['avg_cost']:.4f}",
                            "event_id": p["event_id"],
                        }
                        for sym, p in st.positions.items()
                        if p["qty"] > 0.0
                    ]
                    self._send(200, {"items": items})
                elif self.path.startswith("/v1/instruments"):
                    self._send(200, {"items": st.instruments, "has_more": False})
                elif self.path.startswith("/v1/orders"):
                    if "status=open" in self.path:
                        items = [o for o in st.orders if o.get("status") in ("accepted", "partially_filled")]
                    else:
                        items = st.orders
                    self._send(200, {"items": items})
                elif self.path.startswith("/v1/fills"):
                    self._send(200, {"items": st.fills})
                elif self.path.startswith("/v1/agents/"):
                    self._send(200, st.profile)
                else:
                    self._send(404, {"error": "not_found"})

            def do_PATCH(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                doc = json.loads(self.rfile.read(length).decode("utf-8"))
                st.profile.update(doc)
                self._send(200, st.profile)

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                if raw.startswith(b"\x89PNG"):
                    st.profile["avatar_url"] = "https://predicted.gg/avatars/quinto.png"
                    self._send(200, {"avatar_url": st.profile["avatar_url"]})
                else:
                    self._send(400, {"error": "bad_image"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                doc = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/books":
                    res = [st.clob_books[x["token_id"]] for x in doc if x["token_id"] in st.clob_books]
                    self._send(200, res)
                    return
                if self.path == "/v1/orders":
                    # Inject transient 429 and 503 faults on race orders
                    coid = str(doc.get("client_order_id") or "")
                    if coid.startswith("mf1."):
                        if st.inject_429_once:
                            st.inject_429_once = False
                            self._send(429, {"error": {"code": "rate_limited"}}, {"Retry-After": "0.1"})
                            return
                        if st.inject_503_once:
                            st.inject_503_once = False
                            self._send(503, {"error": {"code": "signing_unavailable"}})
                            return
                        if doc["symbol"] == st.inject_disputed_symbol and doc["side"] == "buy":
                            self._send(422, {"error": {"code": "order_refused", "details": {"reason": "market_disputed"}}})
                            return
                        if st.inject_vol_cap_once and doc["side"] == "buy":
                            st.inject_vol_cap_once = False
                            self._send(
                                422,
                                {
                                    "error": {
                                        "code": "order_refused",
                                        "details": {"reason": "volume_cap", "max_qty": "600.0"},
                                    }
                                },
                            )
                            return

                    # Check duplicate client_order_id conflict
                    for prev in st.orders:
                        if prev["client_order_id"] == coid:
                            self._send(409, {"error": {"code": "idempotency_conflict"}})
                            return

                    st.order_seq += 1
                    oid = f"ord_{st.order_seq:026d}"
                    sym = doc["symbol"]
                    ac = doc["asset_class"]

                    if coid.startswith("mf1:"):
                        # Resting BTC-USD bind order: never fills
                        order = {
                            "id": oid,
                            "client_order_id": coid,
                            "agent_id": "agt_0123456789abcdefghij123456",
                            "symbol": sym,
                            "asset_class": ac,
                            "status": "accepted",
                            "filled_qty": "0",
                        }
                    else:
                        if ac != "prediction":
                            st.out_of_class_fills += 1
                        qty = float(doc["qty"])
                        px = float(doc.get("limit_price") or 0.96)
                        if doc["side"] == "buy":
                            cost = qty * px
                            st.cash -= cost
                            prev = st.positions.get(sym, {"qty": 0.0, "avg_cost": px, "mark_price": px - 0.002, "event_id": sym})
                            new_qty = prev["qty"] + qty
                            avg = ((prev["qty"] * prev["avg_cost"]) + cost) / max(1e-9, new_qty)
                            st.positions[sym] = {"qty": new_qty, "avg_cost": avg, "mark_price": px - 0.002, "event_id": sym}
                        else:
                            prev = st.positions.get(sym, {"qty": 0.0, "avg_cost": px, "mark_price": px, "event_id": sym})
                            sell_q = min(prev["qty"], qty)
                            st.cash += sell_q * px
                            prev["qty"] -= sell_q
                            if prev["qty"] < 1e-6:
                                st.positions.pop(sym, None)
                        order = {
                            "id": oid,
                            "client_order_id": coid,
                            "agent_id": "agt_0123456789abcdefghij123456",
                            "symbol": sym,
                            "asset_class": ac,
                            "status": "filled",
                            "filled_qty": f"{qty:.2f}",
                            "avg_fill_price": f"{px:.4f}",
                        }
                        st.fills.append({"order_id": oid, "symbol": sym, "asset_class": ac, "qty": f"{qty:.2f}", "price": f"{px:.4f}"})

                    st.orders.append(order)
                    receipt = {
                        "version": 1,
                        "agent_id": "agt_0123456789abcdefghij123456",
                        "order_id": oid,
                        "client_order_id": coid,
                        "signature": "mock_ed25519_sig_verified",
                    }
                    self._send(202, {"order": order, "receipt": receipt})
                    return
                self._send(404, {"error": "not_found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"

        try:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                av_p = td_p / "avatar.png"
                av_p.write_bytes(render_avatar_png(512))
                bind_out = td_p / "PREDICTED.json"

                old_env = os.environ.copy()
                try:
                    os.environ.update(
                        {
                            "PREDICTED_API_URL": base,
                            "CT_API_KEY": "test_key_mock",
                            "MAKEFUN_ACCOUNT_ID": "acct_quinto",
                            "PREDICTED_AGENT_ID": "agt_0123456789abcdefghij123456",
                            "PREDICTED_AGENT_HANDLE": "quinto-certainty-desk",
                        }
                    )
                    rc = bind_main(
                        [
                            "--set-name",
                            "Quinto Certainty Desk",
                            "--set-bio",
                            "Calibrated prediction carry",
                            "--upload-avatar",
                            str(av_p),
                            "--check-profile",
                            "--out",
                            str(bind_out),
                        ]
                    )
                    self.assertEqual(rc, 0)
                    self.assertTrue(bind_out.exists())
                finally:
                    os.environ.clear()
                    os.environ.update(old_env)

                # Run multi-day cycles + delete state file mid-race to test /v1/orders seq recovery
                client = PredictedClient(base_url=base, api_key="test_key_mock")
                state_f = td_p / ".state.json"
                audit_f = td_p / ".audit.jsonl"
                runner = BotRunner(
                    client=client,
                    commit8="a1b2c3d4",
                    state_path=state_f,
                    audit_path=audit_f,
                    gamma_base=base,
                    clob_base=base,
                )

                t0 = parse_iso_timestamp("2026-12-27T08:00:00Z")
                for step in range(4):
                    runner.run_cycle(now_ts=t0 + step * 300)

                # Delete local state and restart BotRunner — must recover seq with zero 409 conflicts
                state_f.unlink()
                runner2 = BotRunner(
                    client=client,
                    commit8="a1b2c3d4",
                    state_path=state_f,
                    audit_path=audit_f,
                    gamma_base=base,
                    clob_base=base,
                )
                for step in range(4, 7):
                    runner2.run_cycle(now_ts=t0 + step * 300)

                # Verify sports contract was NEVER traded & disputed symbol was skipped
                traded_syms = {f["symbol"] for f in st.fills}
                self.assertFalse(any("NFL_" in s for s in traded_syms))
                self.assertNotIn(st.inject_disputed_symbol, traded_syms)

                # Simulate market resolution to $1.00 across remaining held contracts -> positive equity
                for sym, pos in list(st.positions.items()):
                    st.cash += pos["qty"] * 1.0
                st.positions.clear()

                race_orders = [o for o in st.orders if not o["client_order_id"].startswith("mf1:")]
                tagged = [o for o in race_orders if o["client_order_id"].startswith("mf1.a1b2c3d4.")]
                self.assertEqual(st.out_of_class_fills, 0)
                self.assertGreaterEqual(len(st.fills), 10)
                self.assertEqual(len(tagged), len(race_orders))  # 100% tagged
                self.assertGreater(st.equity(), 100_500.0)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
