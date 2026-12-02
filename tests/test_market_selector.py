"""Unit tests for MarketSelector: authoritative evidenceOpen / evidenceCutoffAt, NaN guard & LMSR ranking."""

from __future__ import annotations

from datetime import datetime, timezone
import math

from reach_miner.market_selector import (
    MarketSelector,
    dynamic_liquidity_beta,
    lmsr_sequential_payoff,
    shannon_entropy_bits,
)
from reach_miner.models import DelphiMarket
from reach_miner.primary_sensor import parse_competition_markets_json


def test_authoritative_evidence_open_and_cutoff_before_close() -> None:
    as_of = datetime(2026, 12, 1, 18, 0, 0, tzinfo=timezone.utc)
    selector = MarketSelector()

    # Open market whose closesAt is Dec 11 (past old hardcoded Dec 10), but evidenceCutoffAt is Dec 10 23:59 -> ELIGIBLE!
    late_wave_open = DelphiMarket(
        market_id="0x3c8a98eb4ebca3156af93bf85c76bb3ac13ab4b0",
        question="Node.js v26.14.0 before Dec 11",
        category="releases_standards",
        current_probability=0.52,
        resolution_time=datetime(2026, 12, 11, 23, 59, 59, tzinfo=timezone.utc),
        evidence_cutoff_at=datetime(2026, 12, 10, 23, 59, 59, tzinfo=timezone.utc),
        evidence_open=True,
    )
    # Market still open for trading (closesAt Dec 2) but evidenceCutoffAt (Dec 1 07:00) passed & evidenceOpen=False -> FILTERED OUT!
    cutoff_passed = DelphiMarket(
        market_id="0xecace7b63b2e044dd339e7512cf4360713a8e156",
        question="Swiss FSO CPI",
        category="official_statistics",
        current_probability=0.46,
        resolution_time=datetime(2026, 12, 2, 7, 0, 0, tzinfo=timezone.utc),
        evidence_cutoff_at=datetime(2026, 12, 1, 7, 0, 0, tzinfo=timezone.utc),
        evidence_open=True,
    )
    closed_evidence = DelphiMarket(
        market_id="0xbb2666746de61bb1b119398f4db48a53d64e20cd",
        question="Korean Assembly budget",
        category="local_language",
        current_probability=0.68,
        resolution_time=datetime(2026, 12, 2, 14, 59, 0, tzinfo=timezone.utc),
        evidence_cutoff_at=datetime(2026, 12, 2, 14, 59, 0, tzinfo=timezone.utc),
        evidence_open=False,
    )

    eval_ok = selector.evaluate_market(late_wave_open, as_of_utc=as_of)
    eval_cutoff = selector.evaluate_market(cutoff_passed, as_of_utc=as_of)
    eval_closed = selector.evaluate_market(closed_evidence, as_of_utc=as_of)

    assert eval_ok.eligible is True
    assert eval_cutoff.eligible is False
    assert "EVIDENCE_CUTOFF_PASSED" in (eval_cutoff.rejection_reason or "")
    assert eval_closed.eligible is False
    assert eval_closed.rejection_reason == "EVIDENCE_CLOSED_ON_MARKET"


def test_nan_and_out_of_range_odds_are_safely_rejected() -> None:
    as_of = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    selector = MarketSelector()
    for bad_p in (float("nan"), float("inf"), -0.1, 0.0, 1.0, 1.2):
        bad_mkt = DelphiMarket(
            market_id="0x0000000000000000000000000000000000001234",
            question="Bad odds market",
            category="official_statistics",
            current_probability=bad_p,
            resolution_time=datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc),
            evidence_cutoff_at=datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc),
            evidence_open=True,
        )
        res = selector.evaluate_market(bad_mkt, as_of_utc=as_of)
        assert res.eligible is False
        assert "INVALID_MARKET_ODDS" in (res.rejection_reason or "")
        assert math.isfinite(res.shannon_entropy_bits)
        assert math.isfinite(res.priority_score)


def test_lmsr_entropy_sweet_spot_ranking_and_markets_json_parser() -> None:
    as_of = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    selector = MarketSelector()

    assert math.isclose(shannon_entropy_bits(0.50), 1.0, rel_tol=1e-6)
    assert shannon_entropy_bits(0.48) > shannon_entropy_bits(0.85)

    parsed = parse_competition_markets_json(
        [
            {
                "address": "0x1caa8ede6a19d50c0984e0b6101ee1cf1be7035d",
                "question": "Rhine Kaub > 115 cm",
                "category": "weather_energy_crops",
                "marketTier": "A",
                "wave": 2,
                "status": "open",
                "odds": {"yes": 0.569201, "no": 0.430799},
                "closesAt": "2026-12-03T08:00:00.000Z",
                "evidenceCutoffAt": "2026-12-02T12:00:00.000Z",
                "pots": {"judgement": "20000000", "settlement": "30000000"},
                "potsRemaining": {"judgement": "18000000", "settlement": "30000000"},
                "evidenceOpen": True,
                "dataSources": ["https://pegelonline.wsv.de/webservices/rest-api/v2/stations/1d26e504-7f9e-480a-b52c-5932be6549ab/W/measurements.json"],
            },
            {
                "address": "0x9999999999999999999999999999999999999999",
                "question": "Low uncertainty 85% market",
                "category": "votes_government",
                "status": "open",
                "odds": {"yes": 0.85, "no": 0.15},
                "closesAt": "2026-12-03T08:00:00.000Z",
                "evidenceCutoffAt": "2026-12-02T12:00:00.000Z",
                "evidenceOpen": True,
            },
            {
                "address": "0x8888888888888888888888888888888888888888",
                "question": "Extreme 98% market",
                "category": "votes_government",
                "status": "open",
                "odds": {"yes": 0.98, "no": 0.02},
                "closesAt": "2026-12-03T08:00:00.000Z",
                "evidenceCutoffAt": "2026-12-02T12:00:00.000Z",
                "evidenceOpen": True,
            },
        ]
    )
    ranked = selector.select_and_rank(parsed, as_of_utc=as_of, only_eligible=True)
    assert [r.market.market_id for r in ranked] == [
        "0x1caa8ede6a19d50c0984e0b6101ee1cf1be7035d",
        "0x9999999999999999999999999999999999999999",
    ]
    assert ranked[0].in_entropy_sweet_spot is True
    assert ranked[1].in_entropy_sweet_spot is False


def test_arxiv_2606_07434_definition5_lmsr_payoff() -> None:
    beta_low = dynamic_liquidity_beta(100.0, accumulated_quality=0.0)
    beta_high = dynamic_liquidity_beta(100.0, accumulated_quality=5.0)
    assert beta_high > beta_low == 100.0

    gain = lmsr_sequential_payoff(0.45, 0.72, realized_outcome=1, beta=beta_high)
    loss = lmsr_sequential_payoff(0.45, 0.25, realized_outcome=1, beta=beta_high)
    assert gain > 0.0
    assert loss < 0.0
