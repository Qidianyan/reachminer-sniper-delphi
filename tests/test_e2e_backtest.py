"""End-to-end isolated dry-run test using pytest tmp_path (zero mutation of tracked repo artifacts)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import urllib.request

from reach_miner.models import CandidateSignal
from reach_miner.pipeline import run_backtest_and_export_artifacts
from reach_miner.primary_sensor import parse_competition_markets_json
from reach_miner.server import create_tactical_server
from reach_miner.wallet_guard import SingleWalletGuard, derive_dry_run_ephemeral_address


def test_full_e2e_dry_run_pipeline_and_tactical_server_isolated(tmp_path: Path) -> None:
    code_dir = Path(__file__).resolve().parent.parent
    test_wallet = derive_dry_run_ephemeral_address("e2e-tmp-isolation")
    guard = SingleWalletGuard.verify_and_lock(
        test_wallet, test_wallet, test_wallet, is_live_configured=False
    )

    raw_markets = [
        {
            "address": "0x3c8a98eb4ebca3156af93bf85c76bb3ac13ab4b0",
            "question": "Will nodejs.org/dist/index.json list Node.js v26.14.0 or later on or before Dec 11, 2026?",
            "category": "releases_standards",
            "marketTier": "B",
            "wave": 1,
            "status": "open",
            "odds": {"yes": 0.767552, "no": 0.232448},
            "closesAt": "2026-12-11T23:59:59.000Z",
            "evidenceCutoffAt": "2026-12-10T23:59:59.000Z",
            "pots": {"judgement": "20000000", "settlement": "30000000"},
            "potsRemaining": {"judgement": "19000000", "settlement": "30000000"},
            "evidenceOpen": True,
            "dataSources": ["https://nodejs.org/dist/index.json"],
        },
        {
            "address": "0x1caa8ede6a19d50c0984e0b6101ee1cf1be7035d",
            "question": "Will the Rhine water level at Kaub be above 115 cm at 12:00 UTC on Dec 3, 2026?",
            "category": "weather_energy_crops",
            "marketTier": "A",
            "wave": 2,
            "status": "open",
            "odds": {"yes": 0.569201, "no": 0.430799},
            "closesAt": "2026-12-03T08:00:00.000Z",
            "evidenceCutoffAt": "2026-12-02T12:00:00.000Z",
            "pots": {"judgement": "20000000", "settlement": "30000000"},
            "potsRemaining": {"judgement": "18500000", "settlement": "30000000"},
            "evidenceOpen": True,
            "dataSources": ["https://pegelonline.wsv.de/webservices/rest-api/v2/stations/1d26e504-7f9e-480a-b52c-5932be6549ab/W/measurements.json"],
        },
        {
            "address": "0xecace7b63b2e044dd339e7512cf4360713a8e156",
            "question": "Swiss FSO CPI (closed to evidence)",
            "category": "official_statistics",
            "status": "open",
            "odds": {"yes": 0.461221, "no": 0.538779},
            "closesAt": "2026-12-02T07:00:00.000Z",
            "evidenceCutoffAt": "2026-12-01T07:00:00.000Z",
            "evidenceOpen": False,
        },
    ]
    markets = parse_competition_markets_json(raw_markets)
    signals = [
        CandidateSignal(
            signal_id="sig_node_v26_14",
            market_id="0x3c8a98eb4ebca3156af93bf85c76bb3ac13ab4b0",
            observed_at_utc=datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc),
            authoritative_entity="Node.js Release Distribution Index",
            quantitative_fact="Official index lists v26.14.0 on 2026-11-30",
            verbatim_quote="Latest v26 entry: version=v26.14.0, date=2026-11-30",
            source_urls=("https://nodejs.org/dist/index.json",),
            raw_source_text="Latest v26 entry: version=v26.14.0, date=2026-11-30.",
            structured_diff_payload={"version": "v26.14.0", "date": "2026-11-30"},
            direction=1,
            authority_tier=0.99,
            corroborating_sources_count=2,
            criteria_bearing="Satisfies v26.14.0 criterion on or before 2026-12-11.",
        ),
        CandidateSignal(
            signal_id="sig_kaub_122cm",
            market_id="0x1caa8ede6a19d50c0984e0b6101ee1cf1be7035d",
            observed_at_utc=datetime(2026, 12, 1, 19, 30, 0, tzinfo=timezone.utc),
            authoritative_entity="WSV PEGELONLINE (Kaub Station 25700100)",
            quantitative_fact="Rhine gauge at Kaub measured 122.0 cm (+7.0 cm vs 115 cm threshold) on 2026-12-01",
            verbatim_quote="Latest measurement: 122.0 cm at 2026-12-01T19:30:00Z",
            source_urls=("https://pegelonline.wsv.de/webservices/rest-api/v2/stations/1d26e504-7f9e-480a-b52c-5932be6549ab/W/measurements.json",),
            raw_source_text="Latest measurement: 122.0 cm at 2026-12-01T19:30:00Z; +7.0 cm above 115 cm threshold.",
            structured_diff_payload={"latest_cm": 122.0, "threshold_cm": 115.0},
            direction=1,
            authority_tier=0.95,
            corroborating_sources_count=2,
            criteria_bearing="Primary gauge level relative to 115 cm threshold.",
        ),
    ]

    db_file = tmp_path / "miner_ledger.db"
    snap_file = tmp_path / "latest_ledger_snapshot.js"
    report_file = tmp_path / "feedback_report.md"

    summary = run_backtest_and_export_artifacts(
        base_code_dir=code_dir,
        db_path=db_file,
        snapshot_js_path=snap_file,
        feedback_report_path=report_file,
        markets_override=markets,
        signals_override=signals,
        as_of_override=datetime(2026, 12, 1, 18, 0, 0, tzinfo=timezone.utc),
        wallet_guard=guard,
    )

    assert summary["telemetry_status"] == "LIVE_MAINNET_DRY_RUN_VERIFIED"
    assert summary["committed_count"] == 2
    assert summary["qualification"].is_qualified is False  # Dry-run never fakes live qualification
    assert db_file.is_file()
    assert snap_file.is_file()
    assert report_file.is_file()

    report_md = report_file.read_text(encoding="utf-8")
    assert "@gensyn-ai/gensyn-delphi-sdk@2.6.1" in report_md
    assert "$222.79" not in report_md
    assert "/Users/eligo" not in report_md

    srv = create_tactical_server(
        host="127.0.0.1",
        port=0,
        db_path=db_file,
        web_dir=code_dir / "web",
        canonical_wallet=test_wallet,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as r_health:
            assert json.loads(r_health.read().decode("utf-8")) == {"status": "ok", "ledger_exists": True}

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dashboard", timeout=5) as r_dash:
            dash = json.loads(r_dash.read().decode("utf-8"))
            assert dash["telemetry_status"] == "LIVE_MAINNET_DRY_RUN_VERIFIED"
            assert dash["totals"]["live_submitted_count"] == 0
            assert dash["totals"]["combined_usdc"] == 0.0
            assert dash["totals"]["dry_run_ready_count"] == 2
            assert len(dash["submissions"]) == 2
            assert all(s["total_items"] <= 3 for s in dash["submissions"])
            assert len(dash["market_rankings"]) == 3
            assert sum(1 for r in dash["market_rankings"] if not r["eligible"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()
