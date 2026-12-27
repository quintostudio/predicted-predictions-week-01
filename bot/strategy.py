"""Quinto Certainty Engine — Dual-Sleeve CRRA(gamma=10) Prediction Market Strategy.

Combines:
  - Sleeve 1: Risk-free binary Pair-Lock Arbitrage (YES + NO <= 0.985, in-window)
  - Sleeve 2: L2-depth-aware calibrated Near-Resolution Convergence Carry across
              strictly capped, uncorrelated macro/event clusters
  - Sleeve 3: Mark-break stop-loss, early near-par profit harvest, UTC-day profit
              ratchet, daily/weekly drawdown brakes, and hard-gate fill insurance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Iterable

from bot.clusters import classify_topic_cluster, is_excluded_market
from bot.config import StrategyConfig
from bot.polymarket_feed import L2BookSnapshot, PolymarketContract
from bot.predicted_api import AccountSnapshot, InstrumentMeta, PositionSnapshot


@dataclass
class CandidateScore:
    symbol: str
    slug: str
    side: str
    cluster: str
    event_id: str
    neg_risk_group_id: str
    tier: str  # "A_IN_WINDOW" or "B_EXTENDED"
    best_bid: float
    best_ask: float
    vwap_ask: float
    spread: float
    depth_usd: float
    volume_24h: float
    hours_to_end: float
    net_yield: float
    crra_daily_edge: float
    target_weight: float
    recommended_limit_price: float
    price_increment: float
    obi: float


@dataclass
class TradeAction:
    symbol: str
    side: str          # "buy" or "sell"
    order_type: str    # "limit" or "market"
    qty: float
    limit_price: float | None
    reason: str
    sleeve: str        # "pair_lock", "carry_probe", "carry_scale", "stop_loss", "take_profit", "fill_guard"
    expected_price: float
    is_full_close: bool = False
    qty_text: str | None = None


@dataclass
class RiskRuntimeState:
    utc_day: str = ""
    day_start_equity: float = 100_000.0
    peak_equity: float = 100_000.0
    probed_symbols: dict[str, float] = field(default_factory=dict)  # sym -> probe fill price
    cooldown_until: dict[str, float] = field(default_factory=dict)  # sym -> epoch ts
    disputed_symbols: set[str] = field(default_factory=set)
    window_fills_est: int = 0


def snap_price(price: float, increment: float, mode: str = "floor") -> float:
    """Snap a binary price strictly within (0, 1) to an exact multiple of price_increment."""
    inc = increment if increment > 0.0 else 0.001
    steps = price / inc
    if mode == "ceil":
        snapped = math.ceil(steps - 1e-9) * inc
    elif mode == "round":
        snapped = round(steps) * inc
    else:
        snapped = math.floor(steps + 1e-9) * inc
    lo = inc
    hi = 1.0 - inc
    clamped = max(lo, min(hi, snapped))
    decimals = max(0, int(round(-math.log10(inc)))) if inc < 1.0 else 0
    return round(clamped, min(6, decimals + 1))


def format_price(price: float, increment: float) -> str:
    inc = increment if increment > 0.0 else 0.001
    decimals = max(1, int(round(-math.log10(inc)))) if inc < 1.0 else 2
    decimals = min(4, decimals)
    return f"{price:.{decimals}f}"


def floor_qty(qty: float, decimals: int = 2) -> float:
    scale = 10**decimals
    return math.floor(max(0.0, qty) * scale + 1e-9) / scale


def compute_mppm(
    daily_returns: Iterable[float],
    gamma: float = 10.0,
    rf_annual: float = 0.042,
    periods_per_year: float = 365.0,
) -> float:
    """Exact annualized MPPM(gamma) matching make.fun's L1 scorer."""
    rets = list(daily_returns)
    if not rets:
        return 0.0
    rf_per = (1.0 + rf_annual) ** (1.0 / periods_per_year) - 1.0
    terms: list[float] = []
    for r in rets:
        if 1.0 + r <= 0.0:
            return -100.0
        ratio = (1.0 + r) / (1.0 + rf_per)
        terms.append(ratio ** (1.0 - gamma))
    avg_term = sum(terms) / len(terms)
    if avg_term <= 0.0 or not math.isfinite(avg_term):
        return -100.0
    val = (periods_per_year / (1.0 - gamma)) * math.log(avg_term)
    return max(-100.0, val)


def compute_crra_carry_edge(
    vwap_ask: float,
    mid_price: float,
    hours_to_end: float,
    weight: float,
    cfg: StrategyConfig,
) -> tuple[float, float]:
    """Compute (net_yield_to_resolution, daily_crra_certainty_equivalent_edge).

    Models a binary position of portfolio fraction `weight` entered at `vwap_ask`
    with calibrated upset probability `q_hat = (1 - mid) * shrinkage + oracle_floor`,
    assuming our mark-break stop-loss caps average realized loss on adverse news at
    `stop_loss_fraction` of position cost rather than 100% wipeout, while still
    reserving a 35% chance of an instant gap-to-zero shock!
    """
    if vwap_ask <= 0.0 or vwap_ask >= 1.0 or weight <= 0.0:
        return -1.0, -1.0

    fee = vwap_ask * (cfg.estimated_fee_bps / 10_000.0)
    eff_cost = vwap_ask + fee
    if eff_cost >= 1.0:
        return -1.0, -1.0

    net_yield = (1.0 - eff_cost) / eff_cost
    # Conservative calibrated upset probability
    raw_upset = max(0.0, 1.0 - mid_price)
    q_upset = min(0.45, raw_upset * cfg.upset_shrinkage_factor + cfg.oracle_tail_floor)
    q_gap_zero = q_upset * 0.35
    q_stopped = q_upset * 0.65
    q_win = max(0.0, 1.0 - q_upset)

    r_win = weight * net_yield
    # Stopped-out adverse move loses roughly stop_loss_prob_drop + 3c slippage
    stop_frac = min(0.85, (cfg.stop_loss_prob_drop + 0.03) / eff_cost)
    r_stopped = -weight * stop_frac
    r_gap = -weight

    if 1.0 + r_gap <= 0.0:
        return net_yield, -100.0

    gamma = cfg.mppm_gamma
    days = max(0.5, hours_to_end / 24.0)
    # Marginal opportunity cost of deploying `weight` of cash (not 100% of portfolio)
    rf_period = ((1.0 + cfg.rf_annual) ** (days / cfg.periods_per_year)) - 1.0
    rf_marginal = weight * rf_period

    exp_u = (
        q_win * (((1.0 + r_win) / (1.0 + rf_marginal)) ** (1.0 - gamma))
        + q_stopped * (((1.0 + r_stopped) / (1.0 + rf_marginal)) ** (1.0 - gamma))
        + q_gap_zero * (((1.0 + r_gap) / (1.0 + rf_marginal)) ** (1.0 - gamma))
    )
    if exp_u <= 0.0 or not math.isfinite(exp_u):
        return net_yield, -100.0

    # Marginal daily certainty-equivalent return per unit of deployed capital
    ce_portfolio = math.log(exp_u) / (1.0 - gamma)
    ce_daily_on_capital = (ce_portfolio / weight) / days
    return net_yield, ce_daily_on_capital


def single_weight_cap_for_price(ask_price: float, cfg: StrategyConfig) -> float:
    if ask_price >= 0.960:
        return cfg.max_single_weight_high
    if ask_price >= 0.930:
        return cfg.max_single_weight_mid
    return cfg.max_single_weight_low


def choose_entry_limit_price(
    book: L2BookSnapshot,
    vwap_ask: float,
    price_increment: float,
    cfg: StrategyConfig,
) -> float:
    """Choose a disciplined limit price: cross tight books, post inside wide spreads."""
    assert book.best_bid is not None and book.best_ask is not None
    spread = book.spread or 0.0
    if spread <= cfg.passive_spread_threshold:
        # Tight spread: cap at vwap_ask + 1 tick (never above max_entry_ask)
        raw = min(cfg.max_entry_ask, max(book.best_ask, vwap_ask) + price_increment)
        return snap_price(raw, price_increment, mode="floor")
    # Wider spread: step 1-2 ticks above best bid to avoid paying excessive instant spread bleed
    raw = min(book.best_ask - price_increment, book.best_bid + 2.0 * price_increment)
    raw = max(book.best_bid + price_increment, raw)
    return snap_price(min(cfg.max_entry_ask, raw), price_increment, mode="floor")


def score_carry_candidates(
    now_ts: float,
    deadline_ts: float,
    equity: float,
    instruments: dict[str, InstrumentMeta],
    contracts: dict[str, PolymarketContract],
    books: dict[str, L2BookSnapshot],
    cfg: StrategyConfig,
    disputed_symbols: set[str] | None = None,
    day_ratchet_active: bool = False,
) -> list[CandidateScore]:
    """Filter and rank all eligible prediction contracts using live L2 order books."""
    disputed = disputed_symbols or set()
    min_ask_floor = max(cfg.min_entry_ask, 0.950) if day_ratchet_active else cfg.min_entry_ask
    in_window_cutoff = deadline_ts - cfg.deadline_safety_buffer_hours * 3600.0
    fallback_cutoff = now_ts + cfg.fallback_max_days_to_end * 86_400.0

    tier_a: list[CandidateScore] = []
    tier_b: list[CandidateScore] = []

    for sym, inst in instruments.items():
        if not inst.tradable or inst.close_only or inst.resolution_status != "open":
            continue
        if sym in disputed:
            continue
        c = contracts.get(sym)
        if c is None:
            continue
        if is_excluded_market(c.slug, c.question):
            continue
        if c.volume_24h < cfg.min_volume_24h_usd:
            continue

        hours_left = (c.ends_at_ts - now_ts) / 3600.0 if c.ends_at_ts > 0 else 0.0
        if hours_left < cfg.min_hours_to_end:
            continue
        if c.ends_at_ts <= in_window_cutoff:
            tier = "A_IN_WINDOW"
        elif c.ends_at_ts <= fallback_cutoff:
            tier = "B_EXTENDED"
        else:
            continue

        book = books.get(c.token_id)
        if book is None or book.best_bid is None or book.best_ask is None:
            continue
        spread = book.spread or 0.0
        if spread > cfg.max_spread_abs:
            continue
        if tier == "B_EXTENDED" and spread > 0.004:
            continue

        # Dynamically size to available near-touch L2 ask depth (never walk thin books!)
        max_walk_px = min(cfg.max_entry_ask, book.best_ask + 0.005)
        depth_usd = book.ask_depth_usd_within(max_walk_px)
        if depth_usd < cfg.min_l2_depth_usd:
            continue

        provisional_w = single_weight_cap_for_price(book.best_ask, cfg)
        max_usd_by_depth = depth_usd * cfg.max_order_fraction_of_depth
        eff_target_usd = min(equity * provisional_w, max_usd_by_depth)
        if eff_target_usd < cfg.min_order_notional_usd:
            continue

        probe_notional = max(cfg.min_order_notional_usd, eff_target_usd * cfg.probe_tranche_frac)
        vwap_ask, fillable_usd, _ = book.simulate_buy_vwap(probe_notional, max_price=max_walk_px)
        if vwap_ask is None or fillable_usd < probe_notional * 0.90:
            continue
        if not (min_ask_floor <= vwap_ask <= cfg.max_entry_ask):
            continue

        upside = 1.0 - vwap_ask
        if upside <= 0.0 or spread > upside * cfg.max_spread_share_of_upside:
            continue

        target_w = min(single_weight_cap_for_price(vwap_ask, cfg), max_usd_by_depth / max(1.0, equity))
        if target_w * equity < cfg.min_order_notional_usd:
            continue

        mid = book.mid or vwap_ask
        net_yield, crra_daily = compute_crra_carry_edge(vwap_ask, mid, hours_left, target_w, cfg)
        if net_yield < cfg.min_net_yield_to_resolution or crra_daily < cfg.min_crra_daily_edge:
            continue

        rec_limit = choose_entry_limit_price(book, vwap_ask, inst.price_increment, cfg)
        cand = CandidateScore(
            symbol=sym,
            slug=c.slug,
            side=c.side,
            cluster=classify_topic_cluster(c.slug, c.question),
            event_id=inst.event_id or c.slug,
            neg_risk_group_id=inst.neg_risk_group_id,
            tier=tier,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            vwap_ask=vwap_ask,
            spread=spread,
            depth_usd=depth_usd,
            volume_24h=c.volume_24h,
            hours_to_end=hours_left,
            net_yield=net_yield,
            crra_daily_edge=crra_daily,
            target_weight=target_w,
            recommended_limit_price=rec_limit,
            price_increment=inst.price_increment,
            obi=book.order_book_imbalance(),
        )
        if tier == "A_IN_WINDOW":
            tier_a.append(cand)
        else:
            tier_b.append(cand)

    # Sort highest CRRA daily edge first, then tighter spread, then higher volume
    sort_key = lambda c: (c.crra_daily_edge, -c.spread, c.volume_24h)
    tier_a.sort(key=sort_key, reverse=True)
    tier_b.sort(key=sort_key, reverse=True)

    if len(tier_a) >= cfg.min_in_window_positions_before_fallback:
        return tier_a
    return tier_a + tier_b


def find_pair_lock_opportunities(
    now_ts: float,
    deadline_ts: float,
    equity: float,
    instruments: dict[str, InstrumentMeta],
    contracts: dict[str, PolymarketContract],
    books: dict[str, L2BookSnapshot],
    cfg: StrategyConfig,
) -> list[tuple[PolymarketContract, PolymarketContract, float, float, float]]:
    """Detect risk-free YES+NO pair-lock arbitrage resolving inside the race window.

    Returns list of (yes_contract, no_contract, limit_yes, limit_no, qty).
    """
    if not cfg.enable_pair_lock:
        return []
    in_window_cutoff = deadline_ts - cfg.deadline_safety_buffer_hours * 3600.0
    seen_slugs: set[str] = set()
    opps: list[tuple[PolymarketContract, PolymarketContract, float, float, float]] = []

    for sym, c in contracts.items():
        if c.side != "YES" or c.slug in seen_slugs:
            continue
        seen_slugs.add(c.slug)
        if c.ends_at_ts <= now_ts + cfg.min_hours_to_end * 3600.0 or c.ends_at_ts > in_window_cutoff:
            continue
        c_no = contracts.get(c.pair_symbol)
        if c_no is None:
            continue
        i_yes = instruments.get(c.symbol)
        i_no = instruments.get(c_no.symbol)
        if not i_yes or not i_no or not i_yes.tradable or not i_no.tradable or i_yes.close_only or i_no.close_only:
            continue
        b_yes = books.get(c.token_id)
        b_no = books.get(c_no.token_id)
        if not b_yes or not b_no or b_yes.best_ask is None or b_no.best_ask is None:
            continue

        # Target shares such that total cost <= pair_lock_max_notional_frac * equity
        max_usd = equity * cfg.pair_lock_max_notional_frac
        est_sum = b_yes.best_ask + b_no.best_ask
        if est_sum >= cfg.pair_lock_max_combined_ask:
            continue
        target_shares = floor_qty(max_usd / max(0.01, est_sum))
        if target_shares < 10.0:
            continue
        vy, usd_y, qty_y = b_yes.simulate_buy_vwap(target_shares * b_yes.best_ask, max_price=b_yes.best_ask + 0.003)
        vn, usd_n, qty_n = b_no.simulate_buy_vwap(target_shares * b_no.best_ask, max_price=b_no.best_ask + 0.003)
        if vy is None or vn is None:
            continue
        fillable_shares = floor_qty(min(qty_y, qty_n, target_shares) * 0.5)
        if fillable_shares * (vy + vn) < cfg.min_order_notional_usd:
            continue
        if vy + vn <= cfg.pair_lock_max_combined_ask:
            lim_y = snap_price(vy + i_yes.price_increment, i_yes.price_increment, mode="ceil")
            lim_n = snap_price(vn + i_no.price_increment, i_no.price_increment, mode="ceil")
            if lim_y + lim_n <= cfg.pair_lock_max_combined_ask + 0.002:
                opps.append((c, c_no, lim_y, lim_n, fillable_shares))
    opps.sort(key=lambda x: (x[2] + x[3]))
    return opps


def plan_cycle_actions(
    now_ts: float,
    utc_day: str,
    deadline_ts: float,
    account: AccountSnapshot,
    positions: dict[str, PositionSnapshot],
    open_order_symbols: set[str],
    instruments: dict[str, InstrumentMeta],
    contracts: dict[str, PolymarketContract],
    books: dict[str, L2BookSnapshot],
    rt: RiskRuntimeState,
    cfg: StrategyConfig,
) -> list[TradeAction]:
    """Generate the ordered list of risk-checked TradeActions for the current cycle."""
    equity = account.equity
    if rt.utc_day != utc_day:
        rt.utc_day = utc_day
        rt.day_start_equity = equity
    if equity > rt.peak_equity:
        rt.peak_equity = equity

    day_ret = (equity - rt.day_start_equity) / max(1.0, rt.day_start_equity)
    weekly_dd = (equity - rt.peak_equity) / max(1.0, rt.peak_equity)

    actions: list[TradeAction] = []

    # 1. ACTIVE EXITS FIRST: Mark-Break Stop-Loss, Daily Drawdown Trim, and Early Near-Par Harvest
    for sym, pos in positions.items():
        if pos.qty <= 0.0 or sym in open_order_symbols:
            continue
        c = contracts.get(sym)
        book = books.get(c.token_id) if c else None
        live_bid = book.best_bid if (book and book.best_bid is not None) else pos.mark_price
        if live_bid is None or live_bid <= 0.0:
            continue
        inst = instruments.get(sym)
        inc = inst.price_increment if inst else cfg.default_price_increment
        entry_cost = pos.avg_cost if pos.avg_cost > 0.0 else live_bid

        # (a) Probability-break stop-loss: cut before binary wipeout
        if entry_cost - live_bid >= cfg.stop_loss_prob_drop:
            actions.append(
                TradeAction(
                    symbol=sym,
                    side="sell",
                    order_type="market",
                    qty=pos.qty,
                    limit_price=None,
                    reason=f"stop_loss_prob_drop entry={entry_cost:.4f} bid={live_bid:.4f}",
                    sleeve="stop_loss",
                    expected_price=live_bid,
                    is_full_close=True,
                    qty_text=pos.qty_text,
                )
            )
            rt.cooldown_until[sym] = now_ts + cfg.reentry_cooldown_sec * 4
            continue

        # (b) Portfolio daily drawdown trim brake
        if day_ret <= cfg.daily_drawdown_trim_pct and (entry_cost - live_bid) >= 0.03:
            actions.append(
                TradeAction(
                    symbol=sym,
                    side="sell",
                    order_type="market",
                    qty=pos.qty,
                    limit_price=None,
                    reason=f"daily_dd_trim day_ret={day_ret:.4f} bid={live_bid:.4f}",
                    sleeve="stop_loss",
                    expected_price=live_bid,
                    is_full_close=True,
                    qty_text=pos.qty_text,
                )
            )
            rt.cooldown_until[sym] = now_ts + cfg.reentry_cooldown_sec * 6
            continue

        # (c) Early near-par profit harvest (lock >=85% max upside and remove remaining tail risk)
        hours_left = ((c.ends_at_ts - now_ts) / 3600.0) if (c and c.ends_at_ts > 0) else 0.0
        if (
            live_bid >= cfg.take_profit_min_bid
            and entry_cost <= cfg.take_profit_max_entry_cost
            and hours_left >= cfg.take_profit_min_hours_left
        ):
            lim = snap_price(live_bid, inc, mode="floor")
            actions.append(
                TradeAction(
                    symbol=sym,
                    side="sell",
                    order_type="limit",
                    qty=pos.qty,
                    limit_price=lim,
                    reason=f"early_par_harvest entry={entry_cost:.4f} bid={live_bid:.4f} h_left={hours_left:.1f}",
                    sleeve="take_profit",
                    expected_price=lim,
                    is_full_close=True,
                    qty_text=pos.qty_text,
                )
            )
            rt.cooldown_until[sym] = now_ts + cfg.reentry_cooldown_sec * 6

    # Check portfolio entry halt brakes
    entries_paused = (
        day_ret <= cfg.daily_drawdown_pause_pct
        or weekly_dd <= cfg.weekly_drawdown_halt_pct
    )
    if entries_paused:
        return actions

    # Compute current portfolio exposure & cluster allocations
    closing_syms = {a.symbol for a in actions if a.side == "sell"}
    held_positions = {s: p for s, p in positions.items() if p.qty > 0.0 and s not in closing_syms}

    gross_deployed = 0.0
    cluster_usd: dict[str, float] = {}
    used_event_ids: set[str] = set()
    used_neg_risk_ids: set[str] = set()

    for sym, pos in held_positions.items():
        val = pos.qty * (pos.mark_price if pos.mark_price is not None else pos.avg_cost)
        gross_deployed += val
        c = contracts.get(sym)
        inst = instruments.get(sym)
        cl = classify_topic_cluster(c.slug, c.question) if c else f"other:{sym[:16].lower()}"
        cluster_usd[cl] = cluster_usd.get(cl, 0.0) + val
        eid = (inst.event_id if inst and inst.event_id else (pos.event_id or (c.slug if c else sym)))
        used_event_ids.add(eid)
        if inst and inst.neg_risk_group_id:
            used_neg_risk_ids.add(inst.neg_risk_group_id)

    avail_cash = max(0.0, account.cash - equity * cfg.min_cash_reserve_frac)
    gross_room = max(0.0, equity * cfg.max_gross_exposure - gross_deployed)
    budget_remaining = min(avail_cash, gross_room)

    # 2. SLEEVE 1: Risk-free Pair-Lock Arbitrage (when YES+NO < 0.985 in-window)
    if budget_remaining >= cfg.min_order_notional_usd * 2.0 and len(held_positions) + 2 <= cfg.max_positions:
        pair_opps = find_pair_lock_opportunities(now_ts, deadline_ts, equity, instruments, contracts, books, cfg)
        for c_yes, c_no, lim_y, lim_n, shares in pair_opps:
            if c_yes.symbol in held_positions or c_no.symbol in held_positions:
                continue
            if c_yes.symbol in open_order_symbols or c_no.symbol in open_order_symbols:
                continue
            need_usd = shares * (lim_y + lim_n)
            if need_usd > budget_remaining:
                shares = floor_qty(budget_remaining / max(0.01, lim_y + lim_n))
                need_usd = shares * (lim_y + lim_n)
            if need_usd < cfg.min_order_notional_usd * 2.0 or shares < 10.0:
                continue
            actions.append(
                TradeAction(
                    symbol=c_yes.symbol,
                    side="buy",
                    order_type="limit",
                    qty=shares,
                    limit_price=lim_y,
                    reason=f"pair_lock_yes sum={lim_y + lim_n:.4f}",
                    sleeve="pair_lock",
                    expected_price=lim_y,
                )
            )
            actions.append(
                TradeAction(
                    symbol=c_no.symbol,
                    side="buy",
                    order_type="limit",
                    qty=shares,
                    limit_price=lim_n,
                    reason=f"pair_lock_no sum={lim_y + lim_n:.4f}",
                    sleeve="pair_lock",
                    expected_price=lim_n,
                )
            )
            budget_remaining -= need_usd
            used_event_ids.add(c_yes.slug)
            break  # Max 1 pair-lock opened per cycle to avoid open-order spikes

    # 3. SLEEVE 2: Calibrated Near-Resolution Convergence Carry (Probe + Scale-In)
    day_ratchet = day_ret >= cfg.daily_profit_ratchet_pct
    candidates = score_carry_candidates(
        now_ts=now_ts,
        deadline_ts=deadline_ts,
        equity=equity,
        instruments=instruments,
        contracts=contracts,
        books=books,
        cfg=cfg,
        disputed_symbols=rt.disputed_symbols,
        day_ratchet_active=day_ratchet,
    )

    open_slots = max(0, cfg.max_positions - len(held_positions))
    new_orders_this_cycle = 0
    max_new_per_cycle = 4

    for cand in candidates:
        if budget_remaining < cfg.min_order_notional_usd or new_orders_this_cycle >= max_new_per_cycle:
            break
        if cand.symbol in open_order_symbols or now_ts < rt.cooldown_until.get(cand.symbol, 0.0):
            continue

        pos = held_positions.get(cand.symbol)
        target_usd = equity * cand.target_weight
        cluster_used = cluster_usd.get(cand.cluster, 0.0)
        cluster_room = max(0.0, equity * cfg.max_cluster_weight - cluster_used)

        if pos is not None:
            # Second tranche scale-in ONLY if probe filled cleanly within slippage budget
            cur_usd = pos.qty * (pos.mark_price if pos.mark_price is not None else pos.avg_cost)
            add_room = target_usd - cur_usd
            if add_room < cfg.min_order_notional_usd:
                continue
            probe_ref = rt.probed_symbols.get(cand.symbol)
            if probe_ref is not None and pos.avg_cost > probe_ref + cfg.max_fill_slippage_vs_expected:
                continue
            order_usd = min(add_room, cluster_room, budget_remaining, equity * cfg.max_single_order_equity_frac)
            if order_usd < cfg.min_order_notional_usd:
                continue
            qty = floor_qty(order_usd / cand.recommended_limit_price)
            if qty <= 0.0:
                continue
            actions.append(
                TradeAction(
                    symbol=cand.symbol,
                    side="buy",
                    order_type="limit",
                    qty=qty,
                    limit_price=cand.recommended_limit_price,
                    reason=(
                        f"carry_scale tier={cand.tier} cl={cand.cluster} "
                        f"ask={cand.vwap_ask:.4f} yld={cand.net_yield:.4f} crra_d={cand.crra_daily_edge:.5f}"
                    ),
                    sleeve="carry_scale",
                    expected_price=cand.recommended_limit_price,
                )
            )
            budget_remaining -= qty * cand.recommended_limit_price
            cluster_usd[cand.cluster] = cluster_used + qty * cand.recommended_limit_price
            new_orders_this_cycle += 1
        else:
            # New position probe tranche (enforce strict event_id, neg_risk, cluster, and slot caps)
            if open_slots <= 0:
                continue
            if cand.event_id and cand.event_id in used_event_ids:
                continue
            if cand.neg_risk_group_id and cand.neg_risk_group_id in used_neg_risk_ids:
                continue
            if cluster_room < cfg.min_order_notional_usd:
                continue
            probe_usd = min(
                target_usd * cfg.probe_tranche_frac,
                cluster_room,
                budget_remaining,
                equity * cfg.max_single_order_equity_frac,
            )
            if probe_usd < cfg.min_order_notional_usd:
                continue
            qty = floor_qty(probe_usd / cand.recommended_limit_price)
            if qty <= 0.0:
                continue
            actions.append(
                TradeAction(
                    symbol=cand.symbol,
                    side="buy",
                    order_type="limit",
                    qty=qty,
                    limit_price=cand.recommended_limit_price,
                    reason=(
                        f"carry_probe tier={cand.tier} cl={cand.cluster} "
                        f"ask={cand.vwap_ask:.4f} spr={cand.spread:.4f} yld={cand.net_yield:.4f} "
                        f"crra_d={cand.crra_daily_edge:.5f}"
                    ),
                    sleeve="carry_probe",
                    expected_price=cand.recommended_limit_price,
                )
            )
            rt.probed_symbols[cand.symbol] = cand.recommended_limit_price
            budget_remaining -= qty * cand.recommended_limit_price
            cluster_usd[cand.cluster] = cluster_used + qty * cand.recommended_limit_price
            if cand.event_id:
                used_event_ids.add(cand.event_id)
            if cand.neg_risk_group_id:
                used_neg_risk_ids.add(cand.neg_risk_group_id)
            open_slots -= 1
            new_orders_this_cycle += 1

    # 4. FILL-FLOOR SAFEGUARD: Ensure window_fills comfortably exceeds hard gate >= 10
    hours_to_deadline = (deadline_ts - now_ts) / 3600.0
    if (
        not actions
        and hours_to_deadline <= cfg.fill_insurance_start_hours_before_end
        and rt.window_fills_est < cfg.min_target_window_fills
        and budget_remaining >= cfg.fill_insurance_notional_usd
    ):
        for cand in candidates:
            if cand.symbol in open_order_symbols:
                continue
            if cand.vwap_ask >= cfg.fill_insurance_min_ask and cand.spread <= cfg.fill_insurance_max_spread:
                qty = floor_qty(cfg.fill_insurance_notional_usd / cand.best_ask)
                if qty > 0.0:
                    lim = snap_price(cand.best_ask, cand.price_increment, mode="floor")
                    actions.append(
                        TradeAction(
                            symbol=cand.symbol,
                            side="buy",
                            order_type="limit",
                            qty=qty,
                            limit_price=lim,
                            reason=f"fill_guard fills={rt.window_fills_est} ask={cand.best_ask:.4f}",
                            sleeve="fill_guard",
                            expected_price=lim,
                        )
                    )
                    break

    return actions
