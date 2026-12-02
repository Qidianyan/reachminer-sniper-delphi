"""ReachMinerSniperPipeline: Live Mainnet Competition Orchestrator, TS SDK Bridge & Dry-Run Engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable
import uuid

from .evidence_packager import EvidencePackager, JudgeInducementViolationError
from .feedback_exporter import FeedbackTelemetryExporter
from .market_selector import MarketSelector
from .models import (
    AccountLimitsState,
    CandidateSignal,
    DelphiMarket,
    EvidencePacket,
    JudgedSubmissionRecord,
)
from .primary_sensor import PrimarySourceSensor, parse_competition_markets_json
from .quota_sniper import QuotaSniper
from .shadow_judge import CiteCheckVerifier, ShadowJudge
from .wallet_guard import SingleWalletGuard


@dataclass(frozen=True)
class SubmissionGatewayReceipt:
    """Receipt returned by live Mainnet Evidence API or TS-validated dry-run transport."""

    submission_id: str
    verdict: str
    verdict_rationale: str
    official_p_after: float
    stage1_reward_usdc: float
    stage2_settlement_usdc: float
    api_latency_ms: float
    execution_mode: str = "dry_run"  # "live_mainnet" | "dry_run"
    request_id: str = ""


SubmissionTransport = Callable[
    [DelphiMarket, EvidencePacket, float, int], SubmissionGatewayReceipt
]


class TypeScriptSdkBridge:
    """Bridges Python engine with code/ts_gateway (@gensyn-ai/gensyn-delphi-sdk >= 2.6.1)."""

    def __init__(self, ts_gateway_dir: str | Path) -> None:
        self.ts_gateway_dir = Path(ts_gateway_dir)
        self.cli_js = self.ts_gateway_dir / "dist" / "cli.js"

    def is_built(self) -> bool:
        return self.cli_js.is_file()

    def _invoke(self, payload: dict[str, Any], timeout_sec: float = 30.0) -> dict[str, Any]:
        if not self.is_built():
            raise RuntimeError(f"TypeScript gateway not built at {self.cli_js}")
        proc = subprocess.run(
            ["node", str(self.cli_js)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"TS gateway action {payload.get('action')} failed ({proc.returncode}): {err_msg}")
        raw_out = proc.stdout.strip()
        return json.loads(raw_out) if raw_out else {}

    def verify_wallet_and_sign_digest(
        self,
        delphi_wallet: str,
        api_wallet: str,
        dorahacks_wallet: str,
        packet: EvidencePacket,
        external_wallet: str | None = None,
    ) -> dict[str, Any]:
        """Verify EIP-55 SingleWalletGuard & <=3-item packet digest via Node.js/viem."""
        return self._invoke(
            {
                "action": "verify_and_digest",
                "delphiProfileWallet": delphi_wallet,
                "apiBoundWallet": api_wallet,
                "dorahacksWallet": dorahacks_wallet,
                "externalWallet": external_wallet,
                "packet": {
                    "packetId": packet.packet_id,
                    "marketAddress": packet.market_id,
                    "walletAddress": packet.wallet_address,
                    "explanatoryNote": packet.explanatory_note,
                    "sourceLinks": list(packet.source_links),
                    "attachmentHashes": [a.sha256_hex for a in packet.attachments],
                },
            }
        )

    def validate_submission_bundle(self, packet: EvidencePacket) -> dict[str, Any]:
        """Validate <=3 total items & allowed file extensions via TS EvidenceClient schema rules."""
        return self._invoke(
            {
                "action": "validate_bundle",
                "submission": {
                    "packetId": packet.packet_id,
                    "marketAddress": packet.market_id,
                    "walletAddress": packet.wallet_address,
                    "explanatoryNote": packet.explanatory_note,
                    "sourceLinks": list(packet.source_links),
                    "attachments": [
                        {
                            "filename": a.filename,
                            "mediaType": a.media_type,
                            "contentText": a.content_text,
                            "sha256Hex": a.sha256_hex,
                        }
                        for a in packet.attachments
                    ],
                },
            }
        )

    def fetch_competition_markets(self, markets_url: str | None = None) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "fetch_competition_markets",
                **({"marketsJsonUrl": markets_url} if markets_url else {}),
            },
            timeout_sec=20.0,
        )

    def get_terms(self, api_key: str) -> dict[str, Any]:
        return self._invoke({"action": "terms", "apiKey": api_key})

    def accept_terms(self, api_key: str, terms_version: str, human_confirmed: bool) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "accept_terms",
                "apiKey": api_key,
                "termsVersion": terms_version,
                "humanConfirmed": human_confirmed,
            }
        )

    def get_limits(self, api_key: str) -> dict[str, Any]:
        return self._invoke({"action": "limits", "apiKey": api_key})

    def get_entry_state(self, api_key: str, market_address: str) -> dict[str, Any]:
        return self._invoke(
            {"action": "entry_state", "apiKey": api_key, "marketAddress": market_address}
        )

    def list_submissions(
        self,
        api_key: str,
        market_address: str | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "list_submissions",
                "apiKey": api_key,
                "query": {
                    **({"market": market_address} if market_address else {}),
                    **({"agentId": agent_id} if agent_id else {}),
                    "limit": limit,
                },
            }
        )

    def submit_evidence(
        self,
        api_key: str,
        wallet_guard: SingleWalletGuard,
        packet: EvidencePacket,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "submit_evidence",
                "apiKey": api_key,
                "delphiProfileWallet": wallet_guard.delphi_wallet_address,
                "apiBoundWallet": wallet_guard.api_bound_wallet_address,
                "dorahacksWallet": wallet_guard.dorahacks_wallet_address,
                "externalWallet": wallet_guard.external_wallet_address,
                "submission": {
                    "packetId": packet.packet_id,
                    "marketAddress": packet.market_id,
                    "walletAddress": packet.wallet_address,
                    "explanatoryNote": packet.explanatory_note,
                    "sourceLinks": list(packet.source_links),
                    "attachments": [
                        {
                            "filename": a.filename,
                            "mediaType": a.media_type,
                            "contentText": a.content_text,
                            "sha256Hex": a.sha256_hex,
                        }
                        for a in packet.attachments
                    ],
                    "idempotencyKey": idempotency_key or str(uuid.uuid4()),
                },
            },
            timeout_sec=45.0,
        )

    def get_submission(self, api_key: str, submission_id: str) -> dict[str, Any]:
        return self._invoke(
            {"action": "get_submission", "apiKey": api_key, "submissionId": submission_id}
        )

    def wait_submission(
        self,
        api_key: str,
        submission_id: str,
        timeout_ms: int = 300_000,
    ) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "wait_submission",
                "apiKey": api_key,
                "submissionId": submission_id,
                "waitTimeoutMs": timeout_ms,
            },
            timeout_sec=max(30.0, timeout_ms / 1000.0 + 10.0),
        )

    def retry_submission(self, api_key: str, submission_id: str) -> dict[str, Any]:
        return self._invoke(
            {"action": "retry_submission", "apiKey": api_key, "submissionId": submission_id}
        )

    def submit_feedback(
        self,
        api_key: str,
        wallet_address: str,
        area: str,
        text: str,
        title: str | None = None,
        market_id: str | None = None,
        submission_id: str | None = None,
    ) -> dict[str, Any]:
        return self._invoke(
            {
                "action": "submit_feedback",
                "apiKey": api_key,
                "feedback": {
                    "wallet": wallet_address,
                    "area": area,
                    "text": text,
                    **({"title": title} if title else {}),
                    **({"marketId": market_id} if market_id else {}),
                    **({"submissionId": submission_id} if submission_id else {}),
                },
            }
        )

    def list_feedback(self, api_key: str) -> Any:
        return self._invoke({"action": "list_feedback", "apiKey": api_key})


def build_dry_run_transport(ts_bridge: TypeScriptSdkBridge | None = None) -> SubmissionTransport:
    """Pre-submission dry-run validator: validates <=3 items via TS SDK without fabricating live submissions or rewards."""

    def _dry_run(
        market: DelphiMarket,
        packet: EvidencePacket,
        shadow_p_after: float,
        direction: int,
    ) -> SubmissionGatewayReceipt:
        t0 = time.perf_counter()
        if ts_bridge is not None and ts_bridge.is_built():
            val_res = ts_bridge.validate_submission_bundle(packet)
            if not val_res.get("valid"):
                raise RuntimeError(f"TS bundle pre-flight validation failed: {val_res}")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        side_label = "YES" if direction >= 0 else "NO"
        return SubmissionGatewayReceipt(
            submission_id=f"dryrun_{packet.fact_fingerprint_sha256[:12]}",
            verdict="DRY_RUN_READY",
            verdict_rationale=(
                f"Pre-submission dry-run validated ({packet.total_items}/3 items, "
                f"CiteCheck PASS, direction={side_label}, heuristic shift -> {shadow_p_after:.3f}; "
                "awaiting DELPHI_API_ACCESS_KEY for POST /v1/submissions)."
            ),
            official_p_after=market.current_probability,
            stage1_reward_usdc=0.0,
            stage2_settlement_usdc=0.0,
            api_latency_ms=elapsed_ms,
            execution_mode="dry_run",
            request_id="",
        )

    return _dry_run


def build_live_mainnet_transport(
    ts_bridge: TypeScriptSdkBridge,
    api_key: str,
    wallet_guard: SingleWalletGuard,
    poll_result: bool = True,
    wait_timeout_ms: int = 180_000,
) -> SubmissionTransport:
    """Real Delphi Mainnet POST /v1/submissions + GET /v1/submissions/{id} transport."""

    def _live_submit(
        market: DelphiMarket,
        packet: EvidencePacket,
        shadow_p_after: float,
        direction: int,
    ) -> SubmissionGatewayReceipt:
        resp = ts_bridge.submit_evidence(
            api_key=api_key,
            wallet_guard=wallet_guard,
            packet=packet,
        )
        sub_id = str(resp["submissionId"])
        status = str(resp.get("status") or "queued").upper()
        verdict = str(resp.get("verdict") or status).upper()
        rationale = str(resp.get("reason") or resp.get("message") or f"Status={status}")
        req_id = str((resp.get("meta") or {}).get("requestId") or "")
        latency_ms = float(resp.get("latencyMs") or 0.0)
        bounty_usdc = 0.0
        settlement_cap_usdc = 0.0

        bounty_obj = resp.get("bounty")
        if isinstance(bounty_obj, dict) and bounty_obj.get("amount"):
            bounty_usdc = round(int(str(bounty_obj["amount"])) / 1e6, 6)

        if poll_result and status in ("QUEUED", "JUDGING"):
            polled = ts_bridge.wait_submission(api_key, sub_id, timeout_ms=wait_timeout_ms)
            data = polled.get("data") or {}
            status = str(data.get("status") or status).upper()
            markets_arr = data.get("markets") or []
            if markets_arr:
                m_entry = markets_arr[0]
                verdict = str(m_entry.get("verdict") or status).upper()
                rationale = str(m_entry.get("reason") or rationale)
                b_obj = m_entry.get("bounty") or {}
                if isinstance(b_obj, dict) and b_obj.get("amount"):
                    bounty_usdc = round(int(str(b_obj["amount"])) / 1e6, 6)
                if m_entry.get("settlementUpTo"):
                    settlement_cap_usdc = round(int(str(m_entry["settlementUpTo"])) / 1e6, 6)

        return SubmissionGatewayReceipt(
            submission_id=sub_id,
            verdict=verdict if verdict in ("ACCEPTED", "REJECTED", "DUPLICATE", "FAILED", "QUEUED", "JUDGING") else "PENDING",
            verdict_rationale=rationale,
            official_p_after=market.current_probability,
            stage1_reward_usdc=bounty_usdc,
            stage2_settlement_usdc=settlement_cap_usdc,
            api_latency_ms=latency_ms,
            execution_mode="live_mainnet",
            request_id=req_id,
        )

    return _live_submit


def parse_limits_response(limits_resp: dict[str, Any]) -> AccountLimitsState:
    """Normalize GET /v1/limits response (data + standing) into AccountLimitsState."""
    data = limits_resp.get("data", limits_resp)
    standing = data.get("standing") or {}
    y = standing.get("yield") or {}
    rep = standing.get("reputation") or {}
    strikes = standing.get("strikes") or {}
    return AccountLimitsState(
        submits_per_hour=int(data.get("submitsPerHour", 12)),
        submissions_per_market=int(
            standing.get("submissionsPerMarket", data.get("submissionsPerMarket", 3))
        ),
        submits_left_this_hour=int(data.get("submitsLeftThisHour", 12)),
        hour_ends_at_utc=str(data.get("hourEndsAt") or ""),
        daily_cap_left_base_units=str(data.get("dailyCapLeft") or "0"),
        daily_cap_reset_at_utc=data.get("dailyCapResetAt"),
        standing_tier=str(standing.get("tier") or "standard"),
        restricted_reasons=tuple(str(r) for r in (standing.get("restrictedReasons") or [])),
        yield_judged_pairs=int(y.get("judgedPairs", 0)),
        yield_value_nats=float(y.get("value", 0.0)),
        reputation_settled_pairs=int(rep.get("settledPairs", 0)),
        reputation_value_nats=float(rep.get("value", 0.0)),
        strikes_in_window=int(strikes.get("inWindow", 0)),
        strikes_block_at=int(strikes.get("blockAt", 5)),
    )


class ReachMinerSniperPipeline:
    """Coordinates MarketSelector, EvidencePackager, CiteCheck, ShadowJudge, TS SDK & QuotaSniper."""

    def __init__(
        self,
        wallet_guard: SingleWalletGuard,
        db_path: str | Path,
        transport: SubmissionTransport | None = None,
        selector: MarketSelector | None = None,
        packager: EvidencePackager | None = None,
        shadow_judge: ShadowJudge | None = None,
        ts_bridge: TypeScriptSdkBridge | None = None,
    ) -> None:
        self.selector = selector or MarketSelector()
        self.verifier = CiteCheckVerifier()
        self.packager = packager or EvidencePackager(verifier=self.verifier)
        self.shadow_judge = shadow_judge or ShadowJudge()
        self.quota_sniper = QuotaSniper(db_path=db_path, wallet_guard=wallet_guard)
        self.ts_bridge = ts_bridge
        self.transport = transport or build_dry_run_transport(ts_bridge)

    def process_cycle(
        self,
        markets: list[DelphiMarket],
        signals: list[CandidateSignal],
        as_of_utc: datetime,
        markets_fetch_latency_ms: float | None = None,
        telemetry_events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Filter eligible competition markets, evaluate signals, and dispatch compliant <=3-item packets."""
        all_ranked = self.selector.select_and_rank(markets, as_of_utc=as_of_utc, only_eligible=False)
        self.quota_sniper.save_scanned_funnel(all_ranked)
        eligible_map: dict[str, DelphiMarket] = {}

        if markets_fetch_latency_ms is not None:
            self.quota_sniper.record_api_telemetry(
                endpoint="https://competition.delphi.fyi/markets.json",
                http_method="GET",
                status_code=200,
                latency_ms=markets_fetch_latency_ms,
                recorded_at_utc=as_of_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                payload_bytes=len(markets) * 1600,
                note=f"live_markets_total={len(markets)};open={sum(1 for m in markets if m.evidence_open)}",
                sdk_mode="mainnet-v1",
            )

        for ev in telemetry_events or []:
            self.quota_sniper.record_api_telemetry(
                endpoint=str(ev.get("endpoint", "")),
                http_method="GET",
                status_code=int(ev.get("status", 200)),
                latency_ms=float(ev.get("latency_ms", 0.0)),
                recorded_at_utc=str(ev.get("recorded_at_utc", as_of_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))),
                note=str(ev.get("error") or f"market={ev.get('market_id', '')}"),
                sdk_mode="mainnet-v1",
            )

        for rank_entry in all_ranked:
            if rank_entry.eligible:
                eligible_map[rank_entry.market.market_id] = rank_entry.market
                self.quota_sniper.register_market(
                    rank_entry.market,
                    as_of_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                )

        committed_records: list[JudgedSubmissionRecord] = []
        blocked_events: list[dict[str, Any]] = []
        limits = self.quota_sniper.get_account_limits()

        for sig in signals:
            ts_str = sig.observed_at_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if sig.market_id not in eligible_map:
                reason = "MARKET_INELIGIBLE_OR_EVIDENCE_CLOSED"
                self.quota_sniper.record_blocked_attempt(sig.market_id, sig.signal_id, ts_str, reason, 0.0)
                blocked_events.append({"signal_id": sig.signal_id, "reason": reason})
                continue

            live_market = eligible_map[sig.market_id]

            try:
                packet = self.packager.package(
                    signal=sig,
                    wallet_address=self.quota_sniper.wallet_guard.canonical_address,
                )
            except (JudgeInducementViolationError, ValueError) as exc:
                reason = f"PACKAGER_GUARD_BLOCKED:{exc}"
                self.quota_sniper.record_blocked_attempt(sig.market_id, sig.signal_id, ts_str, reason, 0.0)
                blocked_events.append({"signal_id": sig.signal_id, "reason": reason})
                continue

            if self.ts_bridge is not None and self.ts_bridge.is_built():
                bridge_res = self.ts_bridge.verify_wallet_and_sign_digest(
                    self.quota_sniper.wallet_guard.delphi_wallet_address,
                    self.quota_sniper.wallet_guard.api_bound_wallet_address,
                    self.quota_sniper.wallet_guard.dorahacks_wallet_address,
                    packet,
                    external_wallet=self.quota_sniper.wallet_guard.external_wallet_address,
                )
                if not bridge_res.get("verified"):
                    raise RuntimeError(f"TS SDK Bridge rejected packet: {bridge_res}")

            bullets_used = self.quota_sniper.get_bullets_used(sig.market_id)
            effective_max = self.quota_sniper.get_max_bullets_for_market(sig.market_id)
            existing_fps, existing_notes = self.quota_sniper.get_market_history(sig.market_id)
            existing_dirs = self.quota_sniper.get_market_directions(sig.market_id)
            limits = self.quota_sniper.get_account_limits()

            decision = self.shadow_judge.evaluate(
                market=live_market,
                signal=sig,
                packet=packet,
                bullets_used=bullets_used,
                existing_fingerprints=existing_fps,
                existing_notes=existing_notes,
                max_bullets_per_market=effective_max,
                existing_directions=existing_dirs,
                submits_left_this_hour=limits.submits_left_this_hour,
                standing_tier=limits.standing_tier,
            )

            if not decision.allow_fire:
                reason = decision.rejection_reason or "SHADOW_JUDGE_REJECTED"
                self.quota_sniper.record_blocked_attempt(
                    sig.market_id,
                    sig.signal_id,
                    ts_str,
                    reason,
                    decision.abs_delta_p,
                )
                blocked_events.append(
                    {
                        "signal_id": sig.signal_id,
                        "reason": reason,
                        "abs_delta_p": decision.abs_delta_p,
                    }
                )
                continue

            receipt = self.transport(live_market, packet, decision.p_after, sig.direction)
            record = self.quota_sniper.commit_submission(
                market=live_market,
                packet=packet,
                decision=decision,
                submission_id=receipt.submission_id,
                official_p_after=receipt.official_p_after,
                verdict=receipt.verdict,
                verdict_rationale=receipt.verdict_rationale,
                stage1_reward_usdc=receipt.stage1_reward_usdc,
                stage2_settlement_usdc=receipt.stage2_settlement_usdc,
                api_latency_ms=receipt.api_latency_ms,
                execution_mode=receipt.execution_mode,
                request_id=receipt.request_id,
            )
            committed_records.append(record)

        qual = self.quota_sniper.get_qualification_status(live_only=True)
        return {
            "ranked_markets": all_ranked,
            "committed_submissions": committed_records,
            "blocked_events": blocked_events,
            "qualification": qual,
        }

    def close(self) -> None:
        self.quota_sniper.close()


def run_backtest_and_export_artifacts(
    base_code_dir: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    snapshot_js_path: str | Path | None = None,
    feedback_report_path: str | Path | None = None,
    markets_override: list[DelphiMarket] | None = None,
    signals_override: list[CandidateSignal] | None = None,
    as_of_override: datetime | None = None,
    wallet_guard: SingleWalletGuard | None = None,
    transport: SubmissionTransport | None = None,
) -> dict[str, Any]:
    """Run live competition.delphi.fyi/markets.json dry-run (or live submit if opted in) & export artifacts."""
    code_dir = Path(base_code_dir) if base_code_dir else Path(__file__).resolve().parent.parent
    project_root = code_dir.parent

    resolved_db = Path(db_path) if db_path else (code_dir / "data" / "miner_ledger.db")
    if resolved_db.exists():
        resolved_db.unlink()

    guard = wallet_guard or SingleWalletGuard.from_env_or_dry_run()
    ts_bridge = TypeScriptSdkBridge(code_dir / "ts_gateway")
    sensor = PrimarySourceSensor()

    api_key = os.environ.get("DELPHI_API_ACCESS_KEY", "").strip()
    live_submit_opt_in = os.environ.get("REACHMINER_LIVE_SUBMIT", "").strip() == "1"

    fetch_latency_ms: float | None = None
    telemetry_events: list[dict[str, Any]] = []

    if markets_override is not None:
        markets = markets_override
        as_of = as_of_override or datetime.now(timezone.utc)
        signals = signals_override or []
    else:
        markets, as_of, fetch_latency_ms = sensor.fetch_competition_markets()
        signals, telemetry_events = sensor.probe_live_markets(markets) if signals_override is None else (signals_override, [])

    chosen_transport = transport
    if chosen_transport is None:
        if api_key and live_submit_opt_in and guard.is_live_configured and ts_bridge.is_built():
            chosen_transport = build_live_mainnet_transport(ts_bridge, api_key, guard)
        else:
            chosen_transport = build_dry_run_transport(ts_bridge)

    pipeline = ReachMinerSniperPipeline(
        wallet_guard=guard,
        db_path=resolved_db,
        transport=chosen_transport,
        ts_bridge=ts_bridge,
    )
    try:
        if api_key and ts_bridge.is_built() and markets_override is None:
            try:
                limits_raw = ts_bridge.get_limits(api_key)
                pipeline.quota_sniper.sync_limits(parse_limits_response(limits_raw))
            except Exception as exc:
                pipeline.quota_sniper.record_api_telemetry(
                    endpoint="/v1/limits",
                    http_method="GET",
                    status_code=500,
                    latency_ms=0.0,
                    recorded_at_utc=as_of.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    note=f"limits_check_error:{str(exc)[:140]}",
                )

        result = pipeline.process_cycle(
            markets=markets,
            signals=signals,
            as_of_utc=as_of,
            markets_fetch_latency_ms=fetch_latency_ms,
            telemetry_events=telemetry_events,
        )

        snapshot = pipeline.quota_sniper.export_dashboard_snapshot()
        snapshot["lmsr_curve"] = pipeline.selector.generate_lmsr_curve_points()

        resolved_snap = (
            Path(snapshot_js_path)
            if snapshot_js_path
            else (code_dir / "web" / "data" / "latest_ledger_snapshot.js")
        )
        resolved_snap.parent.mkdir(parents=True, exist_ok=True)
        resolved_snap.write_text(
            "window.__REACHMINER_LEDGER_SNAPSHOT__ = "
            + json.dumps(snapshot, indent=2, ensure_ascii=False)
            + ";\n",
            encoding="utf-8",
        )

        exporter = FeedbackTelemetryExporter(pipeline.quota_sniper.conn)
        resolved_report = (
            Path(feedback_report_path)
            if feedback_report_path
            else (project_root / "03_Delphi_Evidence_Markets_API机制对标与工程压测反馈报告.md")
        )
        telemetry_metrics = exporter.export_markdown_report(
            output_path=resolved_report,
            wallet_address=guard.canonical_address,
            is_live_configured=guard.is_live_configured,
        )

        return {
            "db_path": str(resolved_db),
            "snapshot_js_path": str(resolved_snap),
            "feedback_report_path": str(resolved_report),
            "telemetry_status": snapshot["telemetry_status"],
            "markets_scanned": len(markets),
            "open_evidence_markets": sum(1 for m in markets if m.evidence_open),
            "committed_count": len(result["committed_submissions"]),
            "blocked_count": len(result["blocked_events"]),
            "qualification": result["qualification"],
            "telemetry": telemetry_metrics,
        }
    finally:
        pipeline.close()
