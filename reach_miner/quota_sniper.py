"""QuotaSniper: Dynamic Standing-Aware Quota State Machine, Duplicate Refunds, Side Netting & SQLite Ledger."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .models import (
    AccountLimitsState,
    DelphiMarket,
    EvidencePacket,
    JudgedSubmissionRecord,
    QualificationStatus,
    ShadowJudgeDecision,
)
from .wallet_guard import SingleWalletGuard

DEFAULT_MAX_BULLETS_PER_MARKET = 3
MAX_DUPLICATE_REFUNDS_24H = 10
MIN_QUALIFYING_MARKETS = 3
MIN_QUALIFYING_SUBMISSIONS = 10


class QuotaExceededError(RuntimeError):
    """Raised when attempting to exceed tier-aware market/hourly quota or violate direction netting."""


def _utc_hour_bucket(ts_utc: str) -> str:
    return ts_utc[:13] if len(ts_utc) >= 13 else ts_utc


class QuotaSniper:
    """Persists dynamic tier-aware market quotas, Yes/No direction locks, dry-run vs live telemetry."""

    def __init__(self, db_path: str | Path, wallet_guard: SingleWalletGuard) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.execute("PRAGMA journal_mode = WAL")
            self._init_schema()
            self.wallet_guard = SingleWalletGuard.verify_and_lock(
                wallet_guard.delphi_wallet_address,
                wallet_guard.api_bound_wallet_address,
                wallet_guard.dorahacks_wallet_address,
                sqlite_conn=self.conn,
                external_wallet=wallet_guard.external_wallet_address,
                is_live_configured=wallet_guard.is_live_configured,
            )
        except Exception:
            self.conn.close()
            raise

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS market_quotas (
                market_id TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                category TEXT NOT NULL,
                resolution_time_utc TEXT NOT NULL,
                evidence_cutoff_at_utc TEXT NOT NULL DEFAULT '',
                current_probability REAL NOT NULL,
                bullets_used INTEGER NOT NULL DEFAULT 0
                    CHECK (bullets_used >= 0),
                max_bullets INTEGER NOT NULL DEFAULT 3
                    CHECK (max_bullets >= 0),
                locked_direction INTEGER,
                last_updated_utc TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS account_limits (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                standing_tier TEXT NOT NULL DEFAULT 'standard',
                submissions_per_market INTEGER NOT NULL DEFAULT 3,
                submits_per_hour INTEGER NOT NULL DEFAULT 12,
                submits_left_this_hour INTEGER NOT NULL DEFAULT 12,
                hour_ends_at_utc TEXT NOT NULL DEFAULT '',
                daily_cap_left_base_units TEXT NOT NULL DEFAULT '0',
                daily_cap_reset_at_utc TEXT,
                restricted_reasons_json TEXT NOT NULL DEFAULT '[]',
                duplicate_refunds_24h INTEGER NOT NULL DEFAULT 0,
                updated_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );

            CREATE TABLE IF NOT EXISTS evidence_submissions (
                submission_id TEXT PRIMARY KEY,
                packet_id TEXT NOT NULL UNIQUE,
                market_id TEXT NOT NULL REFERENCES market_quotas(market_id),
                wallet_address TEXT NOT NULL,
                bullet_slot INTEGER NOT NULL CHECK (bullet_slot >= 1),
                submitted_at_utc TEXT NOT NULL,
                p_before REAL NOT NULL,
                shadow_p_after REAL NOT NULL,
                official_p_after REAL NOT NULL,
                verdict TEXT NOT NULL CHECK (
                    verdict IN ('DRY_RUN_READY', 'QUEUED', 'JUDGING', 'ACCEPTED', 'REJECTED', 'DUPLICATE', 'FAILED', 'PENDING')
                ),
                verdict_rationale TEXT NOT NULL,
                stage1_reward_usdc REAL NOT NULL DEFAULT 0.0,
                stage2_settlement_usdc REAL NOT NULL DEFAULT 0.0,
                api_latency_ms REAL NOT NULL,
                attachment_count INTEGER NOT NULL CHECK (attachment_count BETWEEN 0 AND 3),
                total_items INTEGER NOT NULL DEFAULT 3 CHECK (total_items BETWEEN 1 AND 3),
                direction INTEGER NOT NULL DEFAULT 1,
                execution_mode TEXT NOT NULL DEFAULT 'dry_run' CHECK (execution_mode IN ('live_mainnet', 'dry_run')),
                request_id TEXT NOT NULL DEFAULT '',
                refunded_as_duplicate INTEGER NOT NULL DEFAULT 0,
                fact_fingerprint_sha256 TEXT NOT NULL,
                explanatory_note TEXT NOT NULL,
                source_links_json TEXT NOT NULL,
                attachments_json TEXT NOT NULL,
                UNIQUE (market_id, fact_fingerprint_sha256)
            );

            CREATE TABLE IF NOT EXISTS blocked_attempts (
                attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL,
                signal_id TEXT NOT NULL,
                attempted_at_utc TEXT NOT NULL,
                rejection_reason TEXT NOT NULL,
                abs_delta_p REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS api_telemetry (
                telemetry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT NOT NULL,
                http_method TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                latency_ms REAL NOT NULL,
                attachment_count INTEGER NOT NULL DEFAULT 0,
                payload_bytes INTEGER NOT NULL DEFAULT 0,
                sdk_mode TEXT NOT NULL DEFAULT 'mainnet-v1',
                note TEXT NOT NULL DEFAULT '',
                recorded_at_utc TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scanned_market_funnel (
                market_id TEXT PRIMARY KEY,
                question TEXT NOT NULL,
                category TEXT NOT NULL,
                prior_p REAL NOT NULL,
                resolution_time_utc TEXT NOT NULL,
                evidence_cutoff_at_utc TEXT NOT NULL DEFAULT '',
                eligible INTEGER NOT NULL,
                rejection_reason TEXT,
                shannon_entropy_bits REAL NOT NULL,
                in_entropy_sweet_spot INTEGER NOT NULL,
                dynamic_beta REAL NOT NULL,
                two_stage_ev_usdc REAL NOT NULL,
                priority_score REAL NOT NULL,
                rank_order INTEGER NOT NULL
            );
            """
        )
        self.conn.execute(
            """
            INSERT OR IGNORE INTO account_limits (singleton_id) VALUES (1)
            """
        )
        self.conn.commit()

    def sync_limits(self, limits: AccountLimitsState, updated_at_utc: str | None = None) -> None:
        """Persist GET /v1/limits standing & hourly/daily caps and apply tier submissionsPerMarket."""
        ts = updated_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.conn:
            self.conn.execute(
                """
                UPDATE account_limits
                SET standing_tier = ?,
                    submissions_per_market = ?,
                    submits_per_hour = ?,
                    submits_left_this_hour = ?,
                    hour_ends_at_utc = ?,
                    daily_cap_left_base_units = ?,
                    daily_cap_reset_at_utc = ?,
                    restricted_reasons_json = ?,
                    duplicate_refunds_24h = ?,
                    updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (
                    limits.standing_tier,
                    limits.submissions_per_market,
                    limits.submits_per_hour,
                    limits.submits_left_this_hour,
                    limits.hour_ends_at_utc,
                    limits.daily_cap_left_base_units,
                    limits.daily_cap_reset_at_utc,
                    json.dumps(list(limits.restricted_reasons)),
                    limits.duplicate_refunds_24h,
                    ts,
                ),
            )
            self.conn.execute(
                "UPDATE market_quotas SET max_bullets = ?",
                (limits.submissions_per_market,),
            )

    def get_account_limits(self) -> AccountLimitsState:
        row = self.conn.execute("SELECT * FROM account_limits WHERE singleton_id = 1").fetchone()
        if row is None:
            return AccountLimitsState()
        return AccountLimitsState(
            submits_per_hour=int(row["submits_per_hour"]),
            submissions_per_market=int(row["submissions_per_market"]),
            submits_left_this_hour=int(row["submits_left_this_hour"]),
            hour_ends_at_utc=str(row["hour_ends_at_utc"]),
            daily_cap_left_base_units=str(row["daily_cap_left_base_units"]),
            daily_cap_reset_at_utc=row["daily_cap_reset_at_utc"],
            standing_tier=str(row["standing_tier"]),
            restricted_reasons=tuple(json.loads(str(row["restricted_reasons_json"]))),
            duplicate_refunds_24h=int(row["duplicate_refunds_24h"]),
        )

    def save_scanned_funnel(self, ranked_entries: list[Any]) -> None:
        """Persist full MarketSelector funnel evaluation into SQLite."""
        with self.conn:
            self.conn.execute("DELETE FROM scanned_market_funnel")
            for idx, entry in enumerate(ranked_entries):
                cutoff_str = getattr(entry, "evidence_cutoff_at_utc", "") or entry.market.resolution_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                self.conn.execute(
                    """
                    INSERT INTO scanned_market_funnel (
                        market_id, question, category, prior_p, resolution_time_utc,
                        evidence_cutoff_at_utc, eligible, rejection_reason,
                        shannon_entropy_bits, in_entropy_sweet_spot, dynamic_beta,
                        two_stage_ev_usdc, priority_score, rank_order
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.market.market_id,
                        entry.market.question,
                        entry.market.category,
                        entry.market.current_probability,
                        entry.market.resolution_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        cutoff_str,
                        1 if entry.eligible else 0,
                        entry.rejection_reason,
                        entry.shannon_entropy_bits,
                        1 if entry.in_entropy_sweet_spot else 0,
                        entry.dynamic_beta,
                        entry.two_stage_ev_usdc,
                        entry.priority_score,
                        idx,
                    ),
                )

    def register_market(self, market: DelphiMarket, updated_at_utc: str) -> None:
        """Upsert market metadata without overwriting bullets_used."""
        res_str = market.resolution_time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff_str = (
            market.evidence_cutoff_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if market.evidence_cutoff_at
            else res_str
        )
        limits = self.get_account_limits()
        effective_max = limits.submissions_per_market
        if market.entry_remaining_on_market is not None:
            used_now = self.get_bullets_used(market.market_id)
            effective_max = min(effective_max, used_now + max(0, market.entry_remaining_on_market))

        self.conn.execute(
            """
            INSERT INTO market_quotas (
                market_id, question, category, resolution_time_utc, evidence_cutoff_at_utc,
                current_probability, bullets_used, max_bullets, last_updated_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(market_id) DO UPDATE SET
                question = excluded.question,
                category = excluded.category,
                resolution_time_utc = excluded.resolution_time_utc,
                evidence_cutoff_at_utc = excluded.evidence_cutoff_at_utc,
                current_probability = excluded.current_probability,
                max_bullets = excluded.max_bullets,
                last_updated_utc = excluded.last_updated_utc
            """,
            (
                market.market_id,
                market.question,
                market.category,
                res_str,
                cutoff_str,
                market.current_probability,
                effective_max,
                updated_at_utc,
            ),
        )
        self.conn.commit()

    def get_bullets_used(self, market_id: str) -> int:
        row = self.conn.execute(
            "SELECT bullets_used FROM market_quotas WHERE market_id = ?",
            (market_id,),
        ).fetchone()
        return int(row["bullets_used"]) if row is not None else 0

    def get_max_bullets_for_market(self, market_id: str) -> int:
        limits = self.get_account_limits()
        row = self.conn.execute(
            "SELECT max_bullets FROM market_quotas WHERE market_id = ?",
            (market_id,),
        ).fetchone()
        if row is None:
            return limits.submissions_per_market
        return min(int(row["max_bullets"]), limits.submissions_per_market)

    def get_remaining_bullets(self, market_id: str) -> int:
        return max(0, self.get_max_bullets_for_market(market_id) - self.get_bullets_used(market_id))

    def get_market_directions(self, market_id: str) -> list[int]:
        """Return active committed directions (+1/-1) on market_id to enforce Yes/No settlement netting."""
        rows = self.conn.execute(
            """
            SELECT direction
            FROM evidence_submissions
            WHERE market_id = ? AND refunded_as_duplicate = 0
            ORDER BY bullet_slot ASC
            """,
            (market_id,),
        ).fetchall()
        return [int(r["direction"]) for r in rows]

    def get_market_history(self, market_id: str) -> tuple[list[str], list[str]]:
        """Return (fact_fingerprints, explanatory_notes) already recorded for market_id."""
        rows = self.conn.execute(
            """
            SELECT fact_fingerprint_sha256, explanatory_note
            FROM evidence_submissions
            WHERE market_id = ?
            ORDER BY bullet_slot ASC
            """,
            (market_id,),
        ).fetchall()
        return (
            [str(r["fact_fingerprint_sha256"]) for r in rows],
            [str(r["explanatory_note"]) for r in rows],
        )

    def record_blocked_attempt(
        self,
        market_id: str,
        signal_id: str,
        attempted_at_utc: str,
        rejection_reason: str,
        abs_delta_p: float,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO blocked_attempts (
                market_id, signal_id, attempted_at_utc, rejection_reason, abs_delta_p
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (market_id, signal_id, attempted_at_utc, rejection_reason, abs_delta_p),
        )
        self.conn.commit()

    def refund_duplicate_slot(self, submission_id: str, refunded_at_utc: str) -> bool:
        """Refund 1 market slot (up to 10/day) and hourly slot if within the same UTC clock hour."""
        with self.conn:
            sub = self.conn.execute(
                """
                SELECT market_id, submitted_at_utc, refunded_as_duplicate
                FROM evidence_submissions
                WHERE submission_id = ?
                """,
                (submission_id,),
            ).fetchone()
            if sub is None or int(sub["refunded_as_duplicate"]) == 1:
                return False

            limits = self.get_account_limits()
            if limits.duplicate_refunds_24h >= MAX_DUPLICATE_REFUNDS_24H:
                self.conn.execute(
                    "UPDATE evidence_submissions SET verdict = 'DUPLICATE' WHERE submission_id = ?",
                    (submission_id,),
                )
                return False

            self.conn.execute(
                """
                UPDATE evidence_submissions
                SET verdict = 'DUPLICATE', refunded_as_duplicate = 1
                WHERE submission_id = ?
                """,
                (submission_id,),
            )
            self.conn.execute(
                """
                UPDATE market_quotas
                SET bullets_used = MAX(0, bullets_used - 1)
                WHERE market_id = ?
                """,
                (sub["market_id"],),
            )
            same_utc_hour = _utc_hour_bucket(str(sub["submitted_at_utc"])) == _utc_hour_bucket(
                refunded_at_utc
            )
            self.conn.execute(
                """
                UPDATE account_limits
                SET duplicate_refunds_24h = duplicate_refunds_24h + 1,
                    submits_left_this_hour = CASE
                        WHEN ? THEN MIN(submits_per_hour, submits_left_this_hour + 1)
                        ELSE submits_left_this_hour
                    END
                WHERE singleton_id = 1
                """,
                (1 if same_utc_hour else 0,),
            )
            return True

    def commit_submission(
        self,
        market: DelphiMarket,
        packet: EvidencePacket,
        decision: ShadowJudgeDecision,
        submission_id: str,
        official_p_after: float,
        verdict: str,
        verdict_rationale: str,
        stage1_reward_usdc: float,
        stage2_settlement_usdc: float,
        api_latency_ms: float,
        execution_mode: str = "dry_run",
        request_id: str = "",
        allow_opposing_side: bool = False,
    ) -> JudgedSubmissionRecord:
        """Atomically consume 1 tier-capped bullet slot, enforce Yes/No netting, and persist record."""
        if packet.wallet_address != self.wallet_guard.canonical_address:
            raise PermissionError(
                f"Packet wallet {packet.wallet_address} != locked wallet {self.wallet_guard.canonical_address}"
            )
        if not decision.allow_fire:
            raise ValueError(f"Cannot commit submission denied by ShadowJudge: {decision.rejection_reason}")
        if execution_mode not in ("live_mainnet", "dry_run"):
            raise ValueError(f"Invalid execution_mode: {execution_mode!r}")

        self.register_market(market, packet.created_at_utc)
        direction_norm = 1 if decision.direction >= 0 else -1

        try:
            with self.conn:
                limits = self.get_account_limits()
                if limits.standing_tier == "blocked" or limits.submissions_per_market <= 0:
                    raise QuotaExceededError("Account standing is blocked (submissionsPerMarket=0)")
                if execution_mode == "live_mainnet" and limits.submits_left_this_hour <= 0:
                    raise QuotaExceededError("Hourly submit limit exhausted (submitsLeftThisHour=0)")

                row = self.conn.execute(
                    "SELECT bullets_used, max_bullets, locked_direction FROM market_quotas WHERE market_id = ?",
                    (market.market_id,),
                ).fetchone()
                used = int(row["bullets_used"]) if row is not None else 0
                effective_max = min(
                    int(row["max_bullets"]) if row is not None else limits.submissions_per_market,
                    limits.submissions_per_market,
                )
                if used >= effective_max:
                    raise QuotaExceededError(
                        f"Market {market.market_id} already consumed {used}/{effective_max} bullets "
                        f"(tier={limits.standing_tier})"
                    )

                existing_dirs = self.get_market_directions(market.market_id)
                if not allow_opposing_side and any(d != direction_norm for d in existing_dirs):
                    raise QuotaExceededError(
                        f"Yes/No settlement netting guard blocked opposing side {direction_norm} "
                        f"on {market.market_id} (existing={existing_dirs})"
                    )

                next_slot = used + 1
                self.conn.execute(
                    """
                    UPDATE market_quotas
                    SET bullets_used = ?,
                        current_probability = ?,
                        locked_direction = COALESCE(locked_direction, ?),
                        last_updated_utc = ?
                    WHERE market_id = ?
                    """,
                    (next_slot, official_p_after, direction_norm, packet.created_at_utc, market.market_id),
                )

                if execution_mode == "live_mainnet":
                    self.conn.execute(
                        """
                        UPDATE account_limits
                        SET submits_left_this_hour = MAX(0, submits_left_this_hour - 1)
                        WHERE singleton_id = 1
                        """
                    )

                attachments_meta = [
                    {
                        "filename": a.filename,
                        "media_type": a.media_type,
                        "sha256_hex": a.sha256_hex,
                        "size_bytes": a.size_bytes,
                    }
                    for a in packet.attachments
                ]
                total_items = (
                    packet.total_items
                    if packet.total_items > 0
                    else (1 if packet.explanatory_note else 0) + len(packet.source_links) + len(packet.attachments)
                )

                self.conn.execute(
                    """
                    INSERT INTO evidence_submissions (
                        submission_id, packet_id, market_id, wallet_address, bullet_slot,
                        submitted_at_utc, p_before, shadow_p_after, official_p_after,
                        verdict, verdict_rationale, stage1_reward_usdc, stage2_settlement_usdc,
                        api_latency_ms, attachment_count, total_items, direction,
                        execution_mode, request_id, fact_fingerprint_sha256,
                        explanatory_note, source_links_json, attachments_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        submission_id,
                        packet.packet_id,
                        market.market_id,
                        packet.wallet_address,
                        next_slot,
                        packet.created_at_utc,
                        decision.p_before,
                        decision.p_after,
                        official_p_after,
                        verdict,
                        verdict_rationale,
                        stage1_reward_usdc,
                        stage2_settlement_usdc,
                        api_latency_ms,
                        len(packet.attachments),
                        total_items,
                        direction_norm,
                        execution_mode,
                        request_id,
                        packet.fact_fingerprint_sha256,
                        packet.explanatory_note,
                        json.dumps(list(packet.source_links)),
                        json.dumps(attachments_meta),
                    ),
                )

                payload_bytes = sum(a.size_bytes for a in packet.attachments) + len(
                    packet.explanatory_note.encode("utf-8")
                )
                endpoint_label = (
                    "/v1/submissions"
                    if execution_mode == "live_mainnet"
                    else "/v1/submissions [DRY-RUN PREFLIGHT]"
                )
                self.conn.execute(
                    """
                    INSERT INTO api_telemetry (
                        endpoint, http_method, status_code, latency_ms,
                        attachment_count, payload_bytes, sdk_mode, note, recorded_at_utc
                    ) VALUES (?, 'POST', ?, ?, ?, ?, 'mainnet-v1', ?, ?)
                    """,
                    (
                        endpoint_label,
                        202 if execution_mode == "live_mainnet" else 0,
                        api_latency_ms,
                        len(packet.attachments),
                        payload_bytes,
                        f"mode={execution_mode};slot={next_slot};items={total_items};verdict={verdict}",
                        packet.created_at_utc,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            if "bullets_used" in str(exc) or "bullet_slot" in str(exc):
                raise QuotaExceededError(f"SQLite atomic constraint blocked bullet commit: {exc}") from exc
            raise

        return JudgedSubmissionRecord(
            submission_id=submission_id,
            packet_id=packet.packet_id,
            market_id=market.market_id,
            wallet_address=packet.wallet_address,
            bullet_slot=next_slot,
            submitted_at_utc=packet.created_at_utc,
            p_before=decision.p_before,
            shadow_p_after=decision.p_after,
            official_p_after=official_p_after,
            verdict=verdict,
            verdict_rationale=verdict_rationale,
            stage1_reward_usdc=stage1_reward_usdc,
            stage2_settlement_usdc=stage2_settlement_usdc,
            api_latency_ms=api_latency_ms,
            attachment_count=len(packet.attachments),
            fact_fingerprint_sha256=packet.fact_fingerprint_sha256,
            explanatory_note=packet.explanatory_note,
            attachments_meta=attachments_meta,
            direction=direction_norm,
            execution_mode=execution_mode,
            total_items=total_items,
            request_id=request_id,
        )

    def record_api_telemetry(
        self,
        endpoint: str,
        http_method: str,
        status_code: int,
        latency_ms: float,
        recorded_at_utc: str,
        attachment_count: int = 0,
        payload_bytes: int = 0,
        note: str = "",
        sdk_mode: str = "mainnet-v1",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO api_telemetry (
                endpoint, http_method, status_code, latency_ms,
                attachment_count, payload_bytes, sdk_mode, note, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                endpoint,
                http_method,
                status_code,
                latency_ms,
                attachment_count,
                payload_bytes,
                sdk_mode,
                note,
                recorded_at_utc,
            ),
        )
        self.conn.commit()

    def get_qualification_status(self, live_only: bool = True) -> QualificationStatus:
        """Count qualification progress; defaults to live_mainnet submissions only (never fakes dry-run as judged)."""
        mode_filter = "AND execution_mode = 'live_mainnet'" if live_only else ""
        row = self.conn.execute(
            f"""
            SELECT
                COUNT(DISTINCT market_id) AS distinct_markets,
                COUNT(*) AS judged_total
            FROM evidence_submissions
            WHERE verdict IN ('ACCEPTED', 'REJECTED', 'JUDGED')
              AND refunded_as_duplicate = 0
              {mode_filter}
            """
        ).fetchone()
        return QualificationStatus(
            distinct_judged_markets=int(row["distinct_markets"]) if row else 0,
            total_judged_submissions=int(row["judged_total"]) if row else 0,
            min_markets_required=MIN_QUALIFYING_MARKETS,
            min_judged_required=MIN_QUALIFYING_SUBMISSIONS,
        )

    def export_dashboard_snapshot(self) -> dict[str, Any]:
        """Export SQLite ledger state with strict Live Telemetry vs Dry-Run Pre-Submission separation."""
        live_qual = self.get_qualification_status(live_only=True)
        limits = self.get_account_limits()
        markets_rows = self.conn.execute(
            """
            SELECT market_id, question, category, resolution_time_utc, evidence_cutoff_at_utc,
                   current_probability, bullets_used, max_bullets, locked_direction, last_updated_utc
            FROM market_quotas
            ORDER BY bullets_used DESC, evidence_cutoff_at_utc ASC, resolution_time_utc ASC
            """
        ).fetchall()
        sub_rows = self.conn.execute(
            """
            SELECT submission_id, packet_id, market_id, wallet_address, bullet_slot,
                   submitted_at_utc, p_before, shadow_p_after, official_p_after,
                   verdict, verdict_rationale, stage1_reward_usdc, stage2_settlement_usdc,
                   api_latency_ms, attachment_count, total_items, direction,
                   execution_mode, request_id, refunded_as_duplicate,
                   fact_fingerprint_sha256, explanatory_note, source_links_json, attachments_json
            FROM evidence_submissions
            ORDER BY submitted_at_utc DESC, bullet_slot DESC
            """
        ).fetchall()
        blocked_rows = self.conn.execute(
            """
            SELECT market_id, signal_id, attempted_at_utc, rejection_reason, abs_delta_p
            FROM blocked_attempts
            ORDER BY attempt_id DESC
            """
        ).fetchall()
        funnel_rows = self.conn.execute(
            """
            SELECT market_id, question, category, prior_p, resolution_time_utc, evidence_cutoff_at_utc,
                   eligible, rejection_reason, shannon_entropy_bits, in_entropy_sweet_spot,
                   dynamic_beta, two_stage_ev_usdc, priority_score
            FROM scanned_market_funnel
            ORDER BY rank_order ASC
            """
        ).fetchall()

        live_rows = [r for r in sub_rows if r["execution_mode"] == "live_mainnet"]
        dry_rows = [r for r in sub_rows if r["execution_mode"] == "dry_run"]

        live_stage1 = sum(float(r["stage1_reward_usdc"]) for r in live_rows)
        live_stage2 = sum(float(r["stage2_settlement_usdc"]) for r in live_rows)
        dry_markets = len({r["market_id"] for r in dry_rows})

        telemetry_mode = (
            "LIVE_SUBMITTED_TELEMETRY"
            if len(live_rows) > 0
            else "LIVE_MAINNET_DRY_RUN_VERIFIED"
        )

        return {
            "telemetry_status": telemetry_mode,
            "wallet_guard": {
                "canonical_wallet": self.wallet_guard.canonical_address,
                "delphi_wallet": self.wallet_guard.delphi_wallet_address,
                "api_bound_wallet": self.wallet_guard.api_bound_wallet_address,
                "dorahacks_wallet": self.wallet_guard.dorahacks_wallet_address,
                "external_wallet": self.wallet_guard.external_wallet_address,
                "separate_external_signer": self.wallet_guard.separate_external_signer,
                "is_live_configured": self.wallet_guard.is_live_configured,
                "sybil_lock_verified": True,
            },
            "account_limits": {
                "standing_tier": limits.standing_tier,
                "submissions_per_market": limits.submissions_per_market,
                "submits_per_hour": limits.submits_per_hour,
                "submits_left_this_hour": limits.submits_left_this_hour,
                "hour_ends_at_utc": limits.hour_ends_at_utc,
                "daily_cap_left_base_units": limits.daily_cap_left_base_units,
                "restricted_reasons": list(limits.restricted_reasons),
                "duplicate_refunds_24h": limits.duplicate_refunds_24h,
            },
            "qualification": {
                "distinct_judged_markets": live_qual.distinct_judged_markets,
                "min_markets_required": live_qual.min_markets_required,
                "total_judged_submissions": live_qual.total_judged_submissions,
                "min_judged_required": live_qual.min_judged_required,
                "is_qualified": live_qual.is_qualified,
                "dry_run_ready_markets": dry_markets,
                "dry_run_ready_packets": len(dry_rows),
            },
            "totals": {
                "stage1_reward_usdc": round(live_stage1, 2),
                "stage2_settlement_usdc": round(live_stage2, 2),
                "combined_usdc": round(live_stage1 + live_stage2, 2),
                "live_submitted_count": len(live_rows),
                "dry_run_ready_count": len(dry_rows),
                "blocked_bad_shots": len(blocked_rows),
            },
            "market_rankings": [
                {
                    "market_id": r["market_id"],
                    "question": r["question"],
                    "category": r["category"],
                    "prior_p": round(float(r["prior_p"]), 4),
                    "resolution_time_utc": r["resolution_time_utc"],
                    "evidence_cutoff_at_utc": r["evidence_cutoff_at_utc"] or r["resolution_time_utc"],
                    "eligible": bool(r["eligible"]),
                    "rejection_reason": r["rejection_reason"],
                    "shannon_entropy_bits": round(float(r["shannon_entropy_bits"]), 4),
                    "in_entropy_sweet_spot": bool(r["in_entropy_sweet_spot"]),
                    "dynamic_beta": round(float(r["dynamic_beta"]), 2),
                    "two_stage_ev_usdc": round(float(r["two_stage_ev_usdc"]), 2),
                    "priority_score": round(float(r["priority_score"]), 2),
                }
                for r in funnel_rows
            ],
            "markets": [
                {
                    "market_id": r["market_id"],
                    "question": r["question"],
                    "category": r["category"],
                    "resolution_time_utc": r["resolution_time_utc"],
                    "evidence_cutoff_at_utc": r["evidence_cutoff_at_utc"] or r["resolution_time_utc"],
                    "current_probability": round(float(r["current_probability"]), 4),
                    "bullets_used": int(r["bullets_used"]),
                    "remaining_bullets": max(0, int(r["max_bullets"]) - int(r["bullets_used"])),
                    "max_bullets": int(r["max_bullets"]),
                    "locked_direction": r["locked_direction"],
                    "last_updated_utc": r["last_updated_utc"],
                }
                for r in markets_rows
            ],
            "submissions": [
                {
                    "submission_id": r["submission_id"],
                    "packet_id": r["packet_id"],
                    "market_id": r["market_id"],
                    "bullet_slot": int(r["bullet_slot"]),
                    "submitted_at_utc": r["submitted_at_utc"],
                    "p_before": round(float(r["p_before"]), 4),
                    "shadow_p_after": round(float(r["shadow_p_after"]), 4),
                    "official_p_after": round(float(r["official_p_after"]), 4),
                    "verdict": r["verdict"],
                    "verdict_rationale": r["verdict_rationale"],
                    "stage1_reward_usdc": round(float(r["stage1_reward_usdc"]), 2),
                    "stage2_settlement_usdc": round(float(r["stage2_settlement_usdc"]), 2),
                    "api_latency_ms": round(float(r["api_latency_ms"]), 1),
                    "attachment_count": int(r["attachment_count"]),
                    "total_items": int(r["total_items"]),
                    "direction": int(r["direction"]),
                    "execution_mode": r["execution_mode"],
                    "request_id": r["request_id"],
                    "refunded_as_duplicate": bool(r["refunded_as_duplicate"]),
                    "fact_fingerprint_sha256": r["fact_fingerprint_sha256"],
                    "explanatory_note": r["explanatory_note"],
                    "source_links": json.loads(r["source_links_json"]),
                    "attachments": json.loads(r["attachments_json"]),
                }
                for r in sub_rows
            ],
            "blocked_attempts": [
                {
                    "market_id": r["market_id"],
                    "signal_id": r["signal_id"],
                    "attempted_at_utc": r["attempted_at_utc"],
                    "rejection_reason": r["rejection_reason"],
                    "abs_delta_p": round(float(r["abs_delta_p"]), 4),
                }
                for r in blocked_rows
            ],
        }

    def close(self) -> None:
        self.conn.close()
