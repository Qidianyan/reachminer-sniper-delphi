"""Unit tests for SingleWalletGuard, external vs profile wallet separation, and server HTTP 409."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import urllib.error
import urllib.request
import pytest

from reach_miner.quota_sniper import QuotaSniper
from reach_miner.server import create_tactical_server
from reach_miner.wallet_guard import (
    SingleWalletGuard,
    SybilGuardViolationError,
    derive_dry_run_ephemeral_address,
    keccak256,
    to_checksum_address,
)

# Official Ethereum EIP-55 specification test vectors (for checksum algorithm verification only)
EIP55_SPEC_VECTORS = [
    "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
    "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
    "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB",
    "0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb",
]

PROFILE_ADDR_A = derive_dry_run_ephemeral_address("test-profile-alpha")
PROFILE_ADDR_B = derive_dry_run_ephemeral_address("test-profile-beta")
EXTERNAL_EOA = derive_dry_run_ephemeral_address("test-external-metamask")


def test_keccak256_empty_and_multiblock() -> None:
    assert (
        keccak256(b"").hex()
        == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    )
    for length in (134, 135, 136, 137, 272):
        assert len(keccak256(b"a" * length)) == 32


@pytest.mark.parametrize("expected_eip55", EIP55_SPEC_VECTORS)
def test_eip55_official_vectors(expected_eip55: str) -> None:
    assert to_checksum_address(expected_eip55.lower()) == expected_eip55
    assert to_checksum_address(expected_eip55.upper().replace("0X", "0x")) == expected_eip55
    assert to_checksum_address(expected_eip55) == expected_eip55


def test_eip55_rejects_bad_mixed_case_and_zero_address() -> None:
    bad_mixed = "0x5aaeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
    with pytest.raises(SybilGuardViolationError, match="EIP-55 checksum mismatch"):
        to_checksum_address(bad_mixed)

    with pytest.raises(SybilGuardViolationError, match="Zero address"):
        to_checksum_address("0x0000000000000000000000000000000000000000")


def test_single_wallet_guard_env_and_external_separation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELPHI_PROFILE_WALLET", raising=False)
    monkeypatch.delenv("DELPHI_WALLET_ADDRESS", raising=False)
    monkeypatch.delenv("DELPHI_API_BOUND_WALLET", raising=False)
    monkeypatch.delenv("DORAHACKS_BUIDL_WALLET", raising=False)
    monkeypatch.delenv("DELPHI_EXTERNAL_WALLET", raising=False)

    with pytest.raises(SybilGuardViolationError, match="not configured"):
        SingleWalletGuard.from_env()

    # Profile wallet differs from MetaMask external EOA -> allowed & distinguished
    monkeypatch.setenv("DELPHI_PROFILE_WALLET", PROFILE_ADDR_A.lower())
    monkeypatch.setenv("DELPHI_EXTERNAL_WALLET", EXTERNAL_EOA)
    guard = SingleWalletGuard.from_env()
    assert guard.canonical_address == PROFILE_ADDR_A
    assert guard.delphi_profile_wallet == PROFILE_ADDR_A
    assert guard.external_wallet_address == EXTERNAL_EOA
    assert guard.separate_external_signer is True

    # Conflicting DELPHI_PROFILE_WALLET vs DELPHI_WALLET_ADDRESS -> must fail
    monkeypatch.setenv("DELPHI_WALLET_ADDRESS", PROFILE_ADDR_B)
    with pytest.raises(SybilGuardViolationError, match="conflicts with"):
        SingleWalletGuard.from_env()


def test_sqlite_lock_and_server_returns_http_409_on_wallet_mismatch(tmp_path: Path) -> None:
    db_file = tmp_path / "server_lock.db"
    web_dir = Path(__file__).resolve().parent.parent / "web"

    guard_a = SingleWalletGuard.verify_and_lock(
        PROFILE_ADDR_A, PROFILE_ADDR_A, PROFILE_ADDR_A, external_wallet=EXTERNAL_EOA
    )
    sniper = QuotaSniper(db_path=db_file, wallet_guard=guard_a)
    sniper.close()

    # Verify DB rejects rotation
    conn = sqlite3.connect(str(db_file))
    try:
        with pytest.raises(SybilGuardViolationError, match="LEDGER WALLET ROTATION FORBIDDEN"):
            SingleWalletGuard.verify_and_lock(PROFILE_ADDR_B, sqlite_conn=conn)
    finally:
        conn.close()

    # Verify tactical HTTP server catches SybilGuardViolationError and returns HTTP 409 JSON (never drops socket)
    srv = create_tactical_server(
        host="127.0.0.1",
        port=0,
        db_path=db_file,
        web_dir=web_dir,
        canonical_wallet=PROFILE_ADDR_B,
    )
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dashboard", timeout=5)
        assert exc_info.value.code == 409
        err_body = json.loads(exc_info.value.read().decode("utf-8"))
        assert err_body["error"]["code"] == "wallet_identity_conflict"
    finally:
        srv.shutdown()
        srv.server_close()
