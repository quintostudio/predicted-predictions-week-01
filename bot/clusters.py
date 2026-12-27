"""Two-layer correlation clustering and sports/event exclusion filter.

Layer 1 uses exchange-provided `event_id` and `neg_risk_group_id` from predicted.gg.
Layer 2 classifies market slugs and titles into macro geopolitical/asset clusters so
correlated risks (e.g., multiple Cuba or BTC barrier markets) cannot stack beyond cap.
"""

from __future__ import annotations

import re

# Single-match sports & esports prefixes where sharp bookmakers eliminate favorite bias
# and binary match upsets create severe negative skew under MPPM(gamma=10).
SPORTS_PREFIXES = (
    "nfl-",
    "nba-",
    "nhl-",
    "mlb-",
    "epl-",
    "ucl-",
    "uel-",
    "mls-",
    "ufc-",
    "mma-",
    "atp-",
    "wta-",
    "cbb-",
    "cfb-",
    "ncaa-",
    "fifa-",
    "laliga-",
    "seriea-",
    "bundesliga-",
    "ligue1-",
    "f1-",
    "nascar-",
    "pga-",
    "cs2-",
    "csgo-",
    "lol-",
    "dota-",
    "val-",
    "valorant-",
    "wnba-",
    "khl-",
    "ipl-",
    "cricket-",
    "rugby-",
    "tennis-",
)

SPORTS_TOKENS = (
    "super-bowl",
    "world-series",
    "nba-finals",
    "stanley-cup",
    "premier-league",
    "champions-league",
    "spread-",
    "moneyline",
    "over-under",
    "total-points",
    "touchdown",
    "goalscorer",
    "-vs-",
)

# Ordered macro topic clusters (token-boundary aware; first match wins)
CLUSTER_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("btc_crypto", ("bitcoin", "btc", "satoshi", "microstrategy", "mstr")),
    ("eth_sol_crypto", ("ethereum", "eth", "solana", "sol", "xrp", "doge", "crypto", "token", "airdrop", "hyperliquid", "binance", "coinbase")),
    ("cuba_latam", ("cuba", "cuban", "diaz-canel", "daz-canel", "havana", "latin-american")),
    ("venezuela_latam", ("venezuela", "maduro", "rodrguez", "rodriguez", "caracas")),
    ("iran_israel_mideast", ("iran", "iranian", "israel", "israeli", "gaza", "hamas", "hezbollah", "lebanon", "netanyahu", "tehran", "strait-of-hormuz", "yemen", "houthi")),
    ("russia_ukraine_eu", ("russia", "russian", "ukraine", "ukrainian", "putin", "zelensky", "nato", "eu-country", "crimea", "moscow", "kyiv")),
    ("china_taiwan_asia", ("china", "chinese", "taiwan", "xi-jinping", "north-korea", "south-korea", "japan", "bangladesh", "hasina", "india", "pakistan")),
    ("ai_tech_models", ("openai", "anthropic", "claude", "gemini", "best-ai-model", "best-ai", "gpt", "grok", "deepseek", "xai", "ai-chip", "nvidia", "jensen-huang", "h200", "b200", "export-control-chip")),
    ("us_politics_policy", ("trump", "biden", "vance", "hegseth", "congress", "senate", "signed-into-law", "clarity-act", "tariff", "supreme-court", "white-house", "pentagon", "shutdown", "cabinet", "impeach", "resign", "secretary-of-defense")),
    ("macro_fed_rates", ("fomc", "federal-reserve", "interest-rate", "rate-cut", "cpi", "inflation", "recession", "gdp", "sp500", "nasdaq", "treasury", "oil-price", "gold-price")),
)

NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def is_excluded_market(slug: str, question: str = "") -> bool:
    """Return True for single-game sports/esports or noisy coin-flip markets."""
    s = slug.lower().strip()
    q = question.lower().strip()
    if any(s.startswith(prefix) for prefix in SPORTS_PREFIXES):
        return True
    if any(tok in s for tok in SPORTS_TOKENS):
        return True
    if " vs. " in q or " vs " in q:
        # Most "Team A vs Team B" markets are single sporting/esports matches
        if any(w in q for w in ("win", "match", "game", "map", "bo3", "bo5", "set", "fc", "united", "city")):
            return True
    return False


def classify_topic_cluster(slug: str, question: str = "") -> str:
    """Map a prediction market into a deterministic macro correlation cluster."""
    slug_low = slug.lower()
    haystack = f"{slug_low} {question.lower()}"
    tokens = set(p for p in NON_ALNUM_RE.split(haystack) if p)
    for cluster_name, keywords in CLUSTER_RULES:
        for kw in keywords:
            if "-" in kw:
                if kw in slug_low or kw.replace("-", " ") in haystack:
                    return cluster_name
            else:
                if kw in tokens:
                    return cluster_name
    parts = [p for p in NON_ALNUM_RE.split(slug_low) if p and p not in ("will", "the", "a", "an", "in", "by", "on", "of", "to", "before", "after", "2026", "2027", "december", "january")]
    prefix = "_".join(parts[:2]) if parts else "misc"
    return f"other:{prefix}"
