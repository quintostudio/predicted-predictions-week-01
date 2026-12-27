"""Configuration and risk budget for Quinto Certainty Desk (predicted-predictions-week-01)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StrategyConfig:
    """All tunable strategy, L2 execution, and MPPM(gamma=10) risk guardrails."""

    # Competition schedule (UTC epoch timestamps / ISO boundaries)
    competition_slug: str = "predicted-predictions-week-01"
    opens_at_iso: str = "2026-12-26T23:47:00Z"
    genesis_after_iso: str = "2026-12-26T18:30:00Z"
    deadline_iso: str = "2027-01-02T23:47:00Z"
    asset_class: str = "prediction"
    time_in_force: str = "gtc"

    # Risk-free benchmark & CRRA objective
    mppm_gamma: float = 10.0
    rf_annual: float = 0.042
    periods_per_year: float = 365.0

    # Resolution horizon tiers (hours)
    min_hours_to_end: float = 4.0
    deadline_safety_buffer_hours: float = 4.0
    fallback_max_days_to_end: float = 14.0
    min_in_window_positions_before_fallback: int = 8

    # Sleeve 2: Calibrated near-resolution carry filters (v4 Pareto-optimal on live L2 sweep)
    min_entry_ask: float = 0.900
    max_entry_ask: float = 0.990
    max_spread_abs: float = 0.012
    max_spread_share_of_upside: float = 0.35
    min_volume_24h_usd: float = 10_000.0
    min_l2_depth_usd: float = 300.0
    max_order_fraction_of_depth: float = 0.35
    estimated_fee_bps: float = 15.0
    min_net_yield_to_resolution: float = 0.0080
    min_crra_daily_edge: float = 0.0005

    # Conservative probability calibration for CRRA(gamma=10) sizing
    # Favorite-longshot empirical shrinkage + irreducible dispute/oracle floor
    upset_shrinkage_factor: float = 0.65
    oracle_tail_floor: float = 0.0015

    # Sleeve 1: Binary Pair-Lock Arbitrage (YES + NO < 1.00 - buffer)
    enable_pair_lock: bool = True
    pair_lock_max_combined_ask: float = 0.985
    pair_lock_max_notional_frac: float = 0.04

    # Portfolio diversification & two-layer correlation caps
    max_gross_exposure: float = 0.55
    min_cash_reserve_frac: float = 0.45
    max_positions: int = 24
    max_cluster_weight: float = 0.065
    max_single_weight_high: float = 0.035   # ask >= 0.960
    max_single_weight_mid: float = 0.028    # 0.930 <= ask < 0.960
    max_single_weight_low: float = 0.020    # 0.900 <= ask < 0.930
    min_order_notional_usd: float = 120.0
    max_single_order_equity_frac: float = 0.20  # safely below predicted.gg 25% cap

    # Two-tranche probed scale-in
    probe_tranche_frac: float = 0.45
    max_fill_slippage_vs_expected: float = 0.008

    # Limit order execution & open-order hygiene
    passive_spread_threshold: float = 0.005
    limit_ttl_sec: int = 480
    max_open_orders: int = 16
    default_price_increment: float = 0.001

    # Active risk exits & profit harvest
    stop_loss_prob_drop: float = 0.075       # exit if live bid drops >= 7.5c below avg_cost
    take_profit_min_bid: float = 0.994       # harvest early if bid >= 0.994
    take_profit_max_entry_cost: float = 0.965
    take_profit_min_hours_left: float = 36.0

    # Portfolio MPPM(gamma=10) drawdown & profit-ratchet brakes
    daily_profit_ratchet_pct: float = 0.0090
    daily_drawdown_pause_pct: float = -0.0100
    daily_drawdown_trim_pct: float = -0.0200
    weekly_drawdown_halt_pct: float = -0.0300

    # Hard-gate fill insurance (target >= 14 fills, hard gate >= 10)
    min_target_window_fills: int = 14
    fill_insurance_start_hours_before_end: float = 96.0
    fill_insurance_notional_usd: float = 250.0
    fill_insurance_min_ask: float = 0.965
    fill_insurance_max_spread: float = 0.003

    # Refresh & polling cadence
    universe_refresh_sec: int = 1800
    gamma_max_markets: int = 600
    clob_batch_size: int = 80
    reentry_cooldown_sec: int = 3600
