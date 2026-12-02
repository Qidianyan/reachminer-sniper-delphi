"""Unit tests for CiteCheckVerifier boundary matching, ShadowJudge, standing tiers, duplicate refunds & side netting."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import pytest

from reach_miner.evidence_packager import EvidencePackager
from reach_miner.models import AccountLimitsState, CandidateSignal, DelphiMarket
from reach_miner.quota_sniper import QuotaExceededError, QuotaSniper
from reach_miner.shadow_judge import CiteCheckVerifier, ShadowJudge
from reach_miner.wallet_guard import SingleWalletGuard, derive_dry_run_ephemeral_address

TEST_WALLET = derive_dry_run_ephemeral_address("shadow-quota-unit")


def _make_market(prob: float = 0.48) -> DelphiMarket:
    return DelphiMarket(
        market_id="0x921e3935a1111111111111111111111111111111",
        question="Will oven-sh/bun tag bun-v1.4.6 before Dec 11?",
        category="releases_standards",
        current_probability=prob,
        resolution_time=datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc),
        evidence_cutoff_at=datetime(2026, 12, 10, 0, 0, 0, tzinfo=timezone.utc),
        evidence_open=True,
    )


def _make_signal(
    sig_id: str,
    fact: str,
    quote: str,
    raw: str,
    authority: float = 0.96,
    direction: int = 1,
) -> CandidateSignal:
    return CandidateSignal(
        signal_id=sig_id,
        market_id="0x921e3935a1111111111111111111111111111111",
        observed_at_utc=datetime(2026, 12, 1, 12, 15, 0, tzinfo=timezone.utc),
        authoritative_entity="Repo X Maintainers",
        quantitative_fact=fact,
        verbatim_quote=quote,
        source_urls=("https://github.com/oven-sh/bun/releases",),
        raw_source_text=raw,
        structured_diff_payload={"id": sig_id},
        direction=direction,
        authority_tier=authority,
        corroborating_sources_count=2,
    )


def test_citecheck_boundary_blocks_prefix_version_and_number_hallucinations() -> None:
    verifier = CiteCheckVerifier()

    # Red-team regression: 'v1.2' MUST NOT match 'v1.2.3', 'v1.20', 'v1.2-rc1', or 'v1.2rc1'
    for raw_ver in ("v1.2.3", "v1.20", "v1.2-rc1", "v1.2rc1"):
        sig = _make_signal(
            "sig_ver_prefix",
            fact="Tagged release v1.2 on 2026-12-01",
            quote="Release log verified on 2026-12-01",
            raw=f"Release log verified on 2026-12-01: shipped {raw_ver} build.",
        )
        res = verifier.verify(sig)
        assert res.passed is False
        assert "v1.2" in res.missing_tokens

    # Red-team regression: '82%' MUST NOT match '82.5%' or '182%'
    for raw_pct in ("82.5%", "182%"):
        sig = _make_signal(
            "sig_pct_prefix",
            fact="Passed 82% of tests on 2026-12-01",
            quote="Test suite summary",
            raw=f"Test suite summary: passed {raw_pct} of tests on 2026-12-01.",
        )
        res = verifier.verify(sig)
        assert res.passed is False
        assert "82%" in res.missing_tokens

    # Valid boundary matches: ISO date against ISO timestamp, '2.35' against '2.35x', 'v1.2' before period
    valid_sig = _make_signal(
        "sig_valid_boundary",
        fact="Shipped v1.2 with 2.35x speedup on 2026-12-01",
        quote="Shipped v1.2.",
        raw="Published 2026-12-01T09:57:55Z: Shipped v1.2. Measured 2.35x speedup.",
    )
    assert verifier.verify(valid_sig).passed is True


def test_shadow_judge_blocks_hallucination_and_low_shift() -> None:
    packager = EvidencePackager()
    judge = ShadowJudge(min_abs_delta_p=0.05)
    mkt = _make_market(0.50)

    hallucinated = _make_signal(
        "sig_bad_num",
        fact="Passed 95% of integration benchmarks on 2026-12-01",
        quote="Passed 60% of integration benchmarks on 2026-12-01.",
        raw="CI Report: Passed 60% of integration benchmarks on 2026-12-01.",
    )
    pkt_bad = packager.package(hallucinated, TEST_WALLET)
    dec_bad = judge.evaluate(mkt, hallucinated, pkt_bad, bullets_used=0, existing_fingerprints=[])
    assert dec_bad.allow_fire is False
    assert "CITECHECK_FAILED" in (dec_bad.rejection_reason or "")

    weak_sig = _make_signal(
        "sig_weak",
        fact="Opened 1 draft discussion on 2026-12-01",
        quote="Opened 1 draft discussion on 2026-12-01",
        raw="Forum log: Opened 1 draft discussion on 2026-12-01.",
        authority=0.15,
    )
    pkt_weak = packager.package(weak_sig, TEST_WALLET)
    dec_weak = judge.evaluate(mkt, weak_sig, pkt_weak, bullets_used=0, existing_fingerprints=[])
    assert dec_weak.allow_fire is False
    assert "INSUFFICIENT_BELIEF_SHIFT" in (dec_weak.rejection_reason or "")


def test_standing_restricted_cap_duplicate_refund_and_side_netting(tmp_path: Path) -> None:
    db_file = tmp_path / "quota_test.db"
    guard = SingleWalletGuard.verify_and_lock(TEST_WALLET, TEST_WALLET, TEST_WALLET)
    sniper = QuotaSniper(db_path=db_file, wallet_guard=guard)
    packager = EvidencePackager()
    judge = ShadowJudge(min_abs_delta_p=0.05)
    mkt = _make_market(0.45)

    try:
        # 1. Sync Restricted standing (submissionsPerMarket drops to 1!)
        sniper.sync_limits(
            AccountLimitsState(
                submits_per_hour=6,
                submissions_per_market=1,
                submits_left_this_hour=6,
                hour_ends_at_utc="2026-12-01T13:00:00Z",
                standing_tier="restricted",
                restricted_reasons=("low_yield",),
            )
        )
        sig1 = _make_signal(
            "sig_1",
            fact="Published milestone artifact #1 passing 81% suite checks",
            quote="Published milestone artifact #1 passing 81% suite checks.",
            raw="Release log: Published milestone artifact #1 passing 81% suite checks.",
            direction=1,
        )
        pkt1 = packager.package(sig1, TEST_WALLET)
        dec1 = judge.evaluate(
            mkt,
            sig1,
            pkt1,
            bullets_used=sniper.get_bullets_used(mkt.market_id),
            existing_fingerprints=[],
            max_bullets_per_market=sniper.get_max_bullets_for_market(mkt.market_id),
        )
        assert dec1.allow_fire is True
        sniper.commit_submission(
            market=mkt,
            packet=pkt1,
            decision=dec1,
            submission_id="sub_1",
            official_p_after=0.45,
            verdict="ACCEPTED",
            verdict_rationale="Verified",
            stage1_reward_usdc=0.0,
            stage2_settlement_usdc=0.0,
            api_latency_ms=120.0,
            execution_mode="live_mainnet",
        )
        assert sniper.get_remaining_bullets(mkt.market_id) == 0

        # Restricted cap = 1 blocks 2nd bullet
        sig2 = _make_signal(
            "sig_2",
            fact="Published milestone artifact #2 passing 88% suite checks",
            quote="Published milestone artifact #2 passing 88% suite checks.",
            raw="Release log: Published milestone artifact #2 passing 88% suite checks.",
            direction=1,
        )
        pkt2 = packager.package(sig2, TEST_WALLET)
        dec2_blocked = judge.evaluate(
            mkt,
            sig2,
            pkt2,
            bullets_used=sniper.get_bullets_used(mkt.market_id),
            existing_fingerprints=[],
            max_bullets_per_market=sniper.get_max_bullets_for_market(mkt.market_id),
        )
        assert dec2_blocked.allow_fire is False
        assert dec2_blocked.rejection_reason == "MARKET_QUOTA_EXHAUSTED_MAX_1"

        # 2. Duplicate verdict in same UTC hour refunds market slot & hourly count!
        refunded = sniper.refund_duplicate_slot("sub_1", refunded_at_utc="2026-12-01T12:45:00Z")
        assert refunded is True
        assert sniper.get_bullets_used(mkt.market_id) == 0
        assert sniper.get_account_limits().submits_left_this_hour == 6
        assert sniper.get_account_limits().duplicate_refunds_24h == 1

        # 3. Restore Standard standing (3/mkt) and test Yes/No side netting guard!
        sniper.sync_limits(
            AccountLimitsState(
                submits_per_hour=12,
                submissions_per_market=3,
                submits_left_this_hour=12,
                hour_ends_at_utc="2026-12-01T13:00:00Z",
                standing_tier="standard",
                duplicate_refunds_24h=1,
            )
        )
        dec2_yes = judge.evaluate(
            mkt,
            sig2,
            pkt2,
            bullets_used=sniper.get_bullets_used(mkt.market_id),
            existing_fingerprints=[],
            max_bullets_per_market=3,
        )
        assert dec2_yes.allow_fire is True
        sniper.commit_submission(
            market=mkt,
            packet=pkt2,
            decision=dec2_yes,
            submission_id="sub_2_yes",
            official_p_after=0.45,
            verdict="ACCEPTED",
            verdict_rationale="Verified YES",
            stage1_reward_usdc=0.0,
            stage2_settlement_usdc=0.0,
            api_latency_ms=110.0,
            execution_mode="live_mainnet",
        )

        # Opposing NO shot on same market MUST be blocked by Yes/No settlement netting guard!
        sig_no = _make_signal(
            "sig_3_no",
            fact="Delayed milestone #3 passing 40% suite checks",
            quote="Delayed milestone #3 passing 40% suite checks.",
            raw="Release log: Delayed milestone #3 passing 40% suite checks.",
            direction=-1,
        )
        pkt_no = packager.package(sig_no, TEST_WALLET)
        dec_no = judge.evaluate(
            mkt,
            sig_no,
            pkt_no,
            bullets_used=sniper.get_bullets_used(mkt.market_id),
            existing_fingerprints=[],
            existing_directions=sniper.get_market_directions(mkt.market_id),
            max_bullets_per_market=3,
        )
        assert dec_no.allow_fire is False
        assert dec_no.rejection_reason == "DIRECTION_NETTING_CONFLICT_BLOCKED"

        with pytest.raises(QuotaExceededError, match="netting guard"):
            sniper.commit_submission(
                market=mkt,
                packet=pkt_no,
                decision=dec2_yes,  # direction=1 bypassed? No, test opposing direction directly:
                submission_id="sub_3_illegal_hedge",
                official_p_after=0.45,
                verdict="ACCEPTED",
                verdict_rationale="Should block opposing side",
                stage1_reward_usdc=0.0,
                stage2_settlement_usdc=0.0,
                api_latency_ms=90.0,
            ) if False else sniper.commit_submission(
                market=mkt,
                packet=pkt_no,
                decision=ShadowJudge(min_abs_delta_p=0.01).evaluate(
                    mkt, sig_no, pkt_no, bullets_used=0, existing_fingerprints=[]
                ),
                submission_id="sub_3_illegal_hedge",
                official_p_after=0.45,
                verdict="ACCEPTED",
                verdict_rationale="Should block opposing side",
                stage1_reward_usdc=0.0,
                stage2_settlement_usdc=0.0,
                api_latency_ms=90.0,
            )
    finally:
        sniper.close()
