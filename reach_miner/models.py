"""Core strongly-typed domain models for ReachMiner-Sniper (Delphi Mainnet Evidence Mining)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class DelphiMarket:
    """Represents a competition market from https://competition.delphi.fyi/markets.json or SDK."""

    market_id: str  # Contract address (0x...)
    question: str
    category: str
    current_probability: float  # Current market trading odds (odds.yes) in (0, 1); NOT forecaster belief
    resolution_time: datetime  # closesAt UTC timestamp
    liquidity_beta_base: float = 100.0
    accumulated_evidence_quality: float = 0.0
    last_evidence_updated_at: datetime | None = None
    primary_sensor_type: str = "official_api"
    primary_sensor_target: str = ""
    status: str = "OPEN"
    evidence_cutoff_at: datetime | None = None  # Authoritative evidenceCutoffAt from markets.json
    evidence_open: bool = True  # Authoritative evidenceOpen flag from markets.json
    resolution_criteria: str = ""
    data_sources: tuple[str, ...] = ()
    delphi_url: str = ""
    market_tier: str = "A"
    wave: int = 1
    judgement_pot_remaining_usdc: float = 20.0
    settlement_pot_usdc: float = 30.0
    entry_can_submit: bool | None = None
    entry_reason: str | None = None
    entry_remaining_on_market: int | None = None


@dataclass(frozen=True)
class MarketRankEntry:
    """Actuarial evaluation of a Delphi market under arXiv:2606.07434."""

    market: DelphiMarket
    eligible: bool
    rejection_reason: str | None
    shannon_entropy_bits: float
    in_entropy_sweet_spot: bool
    dynamic_beta: float
    expected_kl_gain: float
    two_stage_ev_usdc: float
    staleness_hours: float
    priority_score: float
    evidence_cutoff_at_utc: str = ""
    judgement_pot_remaining_usdc: float = 20.0
    market_tier: str = "A"
    wave: int = 1


@dataclass(frozen=True)
class CandidateSignal:
    """Primary-source signal captured from official APIs / feeds / releases."""

    signal_id: str
    market_id: str
    observed_at_utc: datetime
    authoritative_entity: str
    quantitative_fact: str
    verbatim_quote: str
    source_urls: tuple[str, ...]
    raw_source_text: str
    structured_diff_payload: dict[str, Any]
    direction: int  # +1 supports YES outcome, -1 supports NO outcome
    authority_tier: float  # in [0.0, 1.0]
    corroborating_sources_count: int = 2
    criteria_bearing: str = ""


@dataclass(frozen=True)
class AttachmentFile:
    """Supporting file attached to a Delphi Evidence Mining submission (PNG/JPEG/WebP/PDF/TXT/DOC/DOCX/CSV only)."""

    filename: str
    media_type: str
    content_text: str
    sha256_hex: str
    size_bytes: int


@dataclass(frozen=True)
class CiteCheckReport:
    """Deterministic character-level & boundary-aware quantitative verification result."""

    passed: bool
    quote_verified: bool
    quote_char_offset: int
    quantitative_tokens_verified: bool
    missing_tokens: tuple[str, ...]
    raw_source_sha256: str
    failure_reason: str | None = None


@dataclass(frozen=True)
class EvidencePacket:
    """Formatted objective evidence packet obeying <=3 total items (note + links + files <= 3)."""

    packet_id: str
    market_id: str
    wallet_address: str
    explanatory_note: str
    source_links: tuple[str, ...]
    attachments: tuple[AttachmentFile, ...]
    fact_fingerprint_sha256: str
    created_at_utc: str
    cite_check: CiteCheckReport
    total_items: int = 0


@dataclass(frozen=True)
class ShadowJudgeDecision:
    """Local pre-submission evaluation estimating heuristic belief shift against market trading odds."""

    allow_fire: bool
    p_before: float
    p_after: float
    delta_p: float
    abs_delta_p: float
    expected_lmsr_payoff: float
    is_novel_fact: bool
    cite_check_passed: bool
    remaining_bullets_before: int
    recommended_slot: str
    direction: int = 1
    rejection_reason: str | None = None


@dataclass(frozen=True)
class AccountLimitsState:
    """Live account limits & standing snapshot returned by GET /v1/limits."""

    submits_per_hour: int = 12
    submissions_per_market: int = 3
    submits_left_this_hour: int = 12
    hour_ends_at_utc: str = ""
    daily_cap_left_base_units: str = "0"
    daily_cap_reset_at_utc: str | None = None
    standing_tier: str = "standard"
    restricted_reasons: tuple[str, ...] = ()
    yield_judged_pairs: int = 0
    yield_value_nats: float = 0.0
    reputation_settled_pairs: int = 0
    reputation_value_nats: float = 0.0
    strikes_in_window: int = 0
    strikes_block_at: int = 5
    duplicate_refunds_24h: int = 0


@dataclass(frozen=True)
class QualificationStatus:
    """Tracks DoraHacks leaderboard minimum qualifying threshold (>=3 markets, >=10 judged)."""

    distinct_judged_markets: int
    total_judged_submissions: int
    min_markets_required: int = 3
    min_judged_required: int = 10

    @property
    def is_qualified(self) -> bool:
        return (
            self.distinct_judged_markets >= self.min_markets_required
            and self.total_judged_submissions >= self.min_judged_required
        )


@dataclass(frozen=True)
class JudgedSubmissionRecord:
    """Persisted record of a dry-run verified packet or live Delphi Mainnet submission."""

    submission_id: str
    packet_id: str
    market_id: str
    wallet_address: str
    bullet_slot: int
    submitted_at_utc: str
    p_before: float
    shadow_p_after: float
    official_p_after: float
    verdict: str  # "DRY_RUN_READY" | "QUEUED" | "JUDGING" | "ACCEPTED" | "REJECTED" | "DUPLICATE" | "FAILED"
    verdict_rationale: str
    stage1_reward_usdc: float
    stage2_settlement_usdc: float
    api_latency_ms: float
    attachment_count: int
    fact_fingerprint_sha256: str
    explanatory_note: str = ""
    attachments_meta: list[dict[str, Any]] = field(default_factory=list)
    direction: int = 1
    execution_mode: str = "dry_run"  # "live_mainnet" | "dry_run"
    total_items: int = 3
    request_id: str = ""
