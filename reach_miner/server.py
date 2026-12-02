"""Local Tactical Monitoring HTTP Server reading directly from miner_ledger.db."""

from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlparse

from .feedback_exporter import FeedbackTelemetryExporter
from .market_selector import MarketSelector
from .quota_sniper import QuotaSniper
from .wallet_guard import (
    SingleWalletGuard,
    SybilGuardViolationError,
    derive_dry_run_ephemeral_address,
)


def _resolve_server_wallet(db_path: Path, explicit_wallet: str | None) -> tuple[str, bool]:
    """Resolve configured wallet from explicit CLI/env or persisted DB lock without hardcoded test vectors."""
    if explicit_wallet and explicit_wallet.strip():
        return explicit_wallet.strip(), True
    env_wallet = (
        os.environ.get("DELPHI_PROFILE_WALLET", "").strip()
        or os.environ.get("DELPHI_WALLET_ADDRESS", "").strip()
    )
    if env_wallet:
        return env_wallet, True
    if db_path.is_file():
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT canonical_wallet FROM wallet_identity_lock WHERE singleton_id = 1"
            ).fetchone()
            if row and row[0]:
                return str(row[0]), False
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return derive_dry_run_ephemeral_address(), False


def create_tactical_server(
    host: str,
    port: int,
    db_path: Path,
    web_dir: Path,
    canonical_wallet: str = "",
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving code/web/ and SQLite JSON endpoints."""
    selector = MarketSelector()
    resolved_wallet, is_live_cfg = _resolve_server_wallet(db_path, canonical_wallet)

    class TacticalRequestHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(web_dir), **kwargs)

        def _send_json(self, status_code: int, payload: dict) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _open_sniper(self) -> QuotaSniper:
            guard = SingleWalletGuard.verify_and_lock(
                resolved_wallet,
                resolved_wallet,
                resolved_wallet,
                is_live_configured=is_live_cfg,
            )
            return QuotaSniper(db_path=db_path, wallet_guard=guard)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                self._send_json(200, {"status": "ok", "ledger_exists": db_path.is_file()})
                return
            if parsed.path == "/api/dashboard":
                try:
                    sniper = self._open_sniper()
                except SybilGuardViolationError as exc:
                    self._send_json(
                        409,
                        {"error": {"code": "wallet_identity_conflict", "message": str(exc)}},
                    )
                    return
                try:
                    snap = sniper.export_dashboard_snapshot()
                    snap["lmsr_curve"] = selector.generate_lmsr_curve_points()
                    self._send_json(200, snap)
                finally:
                    sniper.close()
                return
            if parsed.path == "/api/feedback-metrics":
                try:
                    sniper = self._open_sniper()
                except SybilGuardViolationError as exc:
                    self._send_json(
                        409,
                        {"error": {"code": "wallet_identity_conflict", "message": str(exc)}},
                    )
                    return
                try:
                    metrics = FeedbackTelemetryExporter(sniper.conn).compute_metrics()
                    self._send_json(200, metrics)
                finally:
                    sniper.close()
                return
            super().do_GET()

        def log_message(self, fmt: str, *args) -> None:
            return

    return ThreadingHTTPServer((host, port), TacticalRequestHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="ReachMiner-Sniper Tactical Console Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--db",
        default=str(Path(__file__).resolve().parent.parent / "data" / "miner_ledger.db"),
    )
    parser.add_argument(
        "--wallet",
        default="",
        help="Delphi profile EIP-55 wallet address (defaults to DELPHI_PROFILE_WALLET / DELPHI_WALLET_ADDRESS)",
    )
    args = parser.parse_args()
    web_dir = Path(__file__).resolve().parent.parent / "web"
    srv = create_tactical_server(
        host=args.host,
        port=args.port,
        db_path=Path(args.db),
        web_dir=web_dir,
        canonical_wallet=args.wallet,
    )
    print(f"ReachMiner-Sniper Console live at http://{args.host}:{args.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
