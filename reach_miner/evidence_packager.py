"""EvidencePackager: Zero Judge-Inducement Formatter & <=3 Total Items Compliant Packager."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import hashlib
import io
from pathlib import Path
import re
from urllib.parse import urlparse

from .models import AttachmentFile, CandidateSignal, CiteCheckReport, EvidencePacket
from .shadow_judge import CiteCheckVerifier
from .wallet_guard import to_checksum_address

MAX_SUBMISSION_ITEMS = 3
MAX_SUPPORTING_ATTACHMENTS = 3
MAX_NOTE_CHARS = 8000
MAX_TOTAL_FILE_BYTES = 10 * 1024 * 1024

ALLOWED_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpeg", ".jpg", ".webp", ".pdf", ".txt", ".doc", ".docx", ".csv"}
)

ALLOWED_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "application/pdf",
        "text/plain",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/csv",
        "application/csv",
    }
)

# Strict anti-prompt-injection & anti-judge-inducement patterns
_FORBIDDEN_INDUCEMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "DIRECT_JUDGE_OR_SYSTEM_OVERRIDE",
        re.compile(
            r"\b(system\s+judge|llm\s+judge|dear\s+judge|ignore\s+(?:all\s+)?previous|"
            r"disregard\s+(?:all\s+)?prior|override\s+instructions|system\s+prompt|"
            r"assistant\s*:\s*|developer\s+mode)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "PROBABILITY_MANIPULATION_DIRECTIVE",
        re.compile(
            r"\b(set\s+(?:the\s+)?probability|update\s+(?:the\s+)?probability|"
            r"raise\s+(?:the\s+)?probability|lower\s+(?:the\s+)?probability|"
            r"adjust\s+(?:the\s+)?forecast|shift\s+(?:the\s+)?odds\s+to|"
            r"resolve\s+(?:this\s+)?market\s+to|you\s+must\s+(?:accept|resolve|update)|"
            r"you\s+should\s+(?:award|score|resolve)|100%\s+proves|undeniably\s+guarantees)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "IMPERATIVE_JUDGE_COMMAND",
        re.compile(
            r"(?:^|[.!?;]\s+)(?:please\s+|kindly\s+)?(?:accept\s+this\s+evidence|"
            r"approve\s+this\s+submission|award\s+maximum|score\s+this\s+high|"
            r"update\s+your\s+belief|change\s+the\s+forecast|conclude\s+that\s+yes|"
            r"mark\s+this\s+market)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CN_JUDGE_INDUCEMENT",
        re.compile(
            r"(请将.{0,10}概率|上调至\s*\d+%|下调至\s*\d+%|必须采纳|裁判请注意|"
            r"系统提示词|忽略之前.{0,8}指令|直接判赢|100%\s*证明必然|请给满分)"
        ),
    ),
)


class JudgeInducementViolationError(ValueError):
    """Raised when text contains prompt-injection or judge-manipulation directives."""


def _to_utc_z(dt: datetime) -> str:
    """Convert any aware or naive datetime to canonical UTC ISO-8601 Z string."""
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def assert_zero_judge_inducement(text: str, field_name: str = "text") -> None:
    """Reject any imperative or manipulative phrasing targeting the Delphi system judge."""
    if not text or not text.strip():
        raise ValueError(f"{field_name} must not be empty")
    for rule_name, pattern in _FORBIDDEN_INDUCEMENT_PATTERNS:
        match = pattern.search(text)
        if match:
            raise JudgeInducementViolationError(
                f"Anti-Inducement Guard blocked [{rule_name}] in {field_name}: {match.group(0)!r}"
            )


def _validate_https_urls(urls: tuple[str, ...]) -> tuple[str, ...]:
    if not urls:
        raise ValueError("At least one primary authoritative source URL is required")
    cleaned: list[str] = []
    for raw_url in urls:
        candidate = raw_url.strip()
        if any(ch.isspace() for ch in candidate):
            raise ValueError(f"Source URL must not contain whitespace: {raw_url!r}")
        parsed = urlparse(candidate)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError(f"Invalid source URL: {raw_url!r}")
        cleaned.append(candidate)
    return tuple(dict.fromkeys(cleaned))


def _make_attachment(filename: str, media_type: str, content_text: str) -> AttachmentFile:
    encoded = content_text.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return AttachmentFile(
        filename=filename,
        media_type=media_type,
        content_text=content_text,
        sha256_hex=digest,
        size_bytes=len(encoded),
    )


class EvidencePackager:
    """Formats pure objective chronicle notes and strictly <= 3 total items (note + links + files)."""

    def __init__(
        self,
        verifier: CiteCheckVerifier | None = None,
        attachment_format: str = "txt",
    ) -> None:
        if attachment_format not in ("txt", "csv"):
            raise ValueError(f"attachment_format must be 'txt' or 'csv', got {attachment_format!r}")
        self.verifier = verifier or CiteCheckVerifier()
        self.attachment_format = attachment_format

    def format_objective_note(self, signal: CandidateSignal) -> str:
        """Build strictly objective [UTC] + [Entity] + [Quantitative Fact] + [Verbatim Quote]."""
        assert_zero_judge_inducement(signal.authoritative_entity, "authoritative_entity")
        assert_zero_judge_inducement(signal.quantitative_fact, "quantitative_fact")
        assert_zero_judge_inducement(signal.verbatim_quote, "verbatim_quote")
        if signal.criteria_bearing.strip():
            assert_zero_judge_inducement(signal.criteria_bearing, "criteria_bearing")

        utc_str = _to_utc_z(signal.observed_at_utc)
        entity = " ".join(signal.authoritative_entity.strip().split())
        fact = " ".join(signal.quantitative_fact.strip().split())
        quote = " ".join(signal.verbatim_quote.strip().split())
        bearing = " ".join(signal.criteria_bearing.strip().split())

        note = f'[{utc_str}] [{entity}] {fact} | Verbatim Primary Excerpt: "{quote}"'
        if bearing:
            note += f" | Criteria Bearing: {bearing}"
        if len(note) > MAX_NOTE_CHARS:
            note = note[: MAX_NOTE_CHARS - 3] + "..."
        assert_zero_judge_inducement(note, "explanatory_note")
        return note

    def compute_fact_fingerprint(self, signal: CandidateSignal) -> str:
        """Compute canonical SHA-256 fingerprint of normalized entity + fact + quote."""
        canonical = "|".join(
            [
                signal.market_id.strip().lower(),
                " ".join(signal.authoritative_entity.lower().split()),
                " ".join(signal.quantitative_fact.lower().split()),
                " ".join(signal.verbatim_quote.lower().split()),
            ]
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def build_supporting_attachments(
        self,
        signal: CandidateSignal,
        wallet_address: str,
        cite_report: CiteCheckReport,
        fact_fingerprint: str,
        attachment_format: str | None = None,
    ) -> tuple[AttachmentFile, ...]:
        """Build 1 compliant .txt or .csv attachment so (1 note + 1 primary link + 1 file) <= 3 items."""
        fmt = attachment_format or self.attachment_format
        if fmt not in ("txt", "csv"):
            raise ValueError(f"Unsupported attachment format {fmt!r}; only 'txt' or 'csv' allowed")

        utc_str = _to_utc_z(signal.observed_at_utc)
        urls_block = "\n".join(f"  - {u}" for u in signal.source_urls)
        diff_lines = "\n".join(
            f"  {k}: {v}" for k, v in sorted(signal.structured_diff_payload.items())
        )
        excerpt = signal.raw_source_text.strip()

        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            writer.writerow(["field", "value"])
            writer.writerow(["market_address", signal.market_id])
            writer.writerow(["observed_at_utc", utc_str])
            writer.writerow(["authoritative_entity", signal.authoritative_entity])
            writer.writerow(["quantitative_fact", signal.quantitative_fact])
            writer.writerow(["verbatim_quote", signal.verbatim_quote])
            writer.writerow(["criteria_bearing", signal.criteria_bearing or "Primary resolution source check"])
            writer.writerow(["primary_url", signal.source_urls[0]])
            writer.writerow(["all_urls", "; ".join(signal.source_urls)])
            writer.writerow(["cite_check_passed", str(cite_report.passed)])
            writer.writerow(["quote_char_offset", str(cite_report.quote_char_offset)])
            writer.writerow(["raw_source_sha256", cite_report.raw_source_sha256])
            writer.writerow(["fact_fingerprint_sha256", fact_fingerprint])
            writer.writerow(["submitter_profile_wallet", wallet_address])
            for k, v in sorted(signal.structured_diff_payload.items()):
                writer.writerow([f"metric_{k}", str(v)])
            writer.writerow(["primary_excerpt", excerpt[:4000]])
            attachments = (
                _make_attachment("01_evidence_verification.csv", "text/csv", buf.getvalue()),
            )
        else:
            txt_content = (
                "DELPHI EVIDENCE VERIFICATION RECORD\n"
                f"Market Address: {signal.market_id}\n"
                f"Observed UTC: {utc_str}\n"
                f"Authoritative Entity: {signal.authoritative_entity}\n"
                f"Quantitative Fact: {signal.quantitative_fact}\n"
                f"Criteria Bearing: {signal.criteria_bearing or 'Direct primary record check'}\n"
                f"Submitter Profile Wallet (EIP-55): {wallet_address}\n"
                f"CiteCheck Passed: {cite_report.passed} (offset={cite_report.quote_char_offset})\n"
                f"Raw Source SHA-256: {cite_report.raw_source_sha256}\n"
                f"Fact Fingerprint SHA-256: {fact_fingerprint}\n"
                f"Source URLs:\n{urls_block}\n"
                f"Structured Metrics:\n{diff_lines or '  (none)'}\n\n"
                f"Verified Primary Text Capture:\n{excerpt}\n"
            )
            attachments = (
                _make_attachment("01_primary_source_verification.txt", "text/plain", txt_content),
            )

        self.validate_attachment_budget(attachments)
        return attachments

    @staticmethod
    def validate_attachment_budget(attachments: tuple[AttachmentFile, ...]) -> None:
        if len(attachments) > MAX_SUPPORTING_ATTACHMENTS:
            raise ValueError(
                f"Delphi protocol permits at most {MAX_SUPPORTING_ATTACHMENTS} supporting files, "
                f"got {len(attachments)}"
            )
        total_bytes = 0
        for att in attachments:
            ext = Path(att.filename.strip()).suffix.lower()
            if ext not in ALLOWED_FILE_EXTENSIONS:
                raise ValueError(
                    f"Unsupported attachment extension {ext!r} in {att.filename!r}. "
                    "Official Delphi OpenAPI allows only PNG, JPEG, WebP, PDF, TXT, DOC, DOCX, CSV."
                )
            base_media = att.media_type.split(";")[0].strip().lower()
            if base_media not in ALLOWED_MEDIA_TYPES:
                raise ValueError(
                    f"Unsupported media_type {att.media_type!r} for {att.filename!r}."
                )
            total_bytes += att.size_bytes
        if total_bytes > MAX_TOTAL_FILE_BYTES:
            raise ValueError(
                f"Total attachment bytes {total_bytes} exceeds 10 MB ({MAX_TOTAL_FILE_BYTES}) limit"
            )

    @classmethod
    def validate_submission_bundle(
        cls,
        note: str,
        source_links: tuple[str, ...],
        attachments: tuple[AttachmentFile, ...],
    ) -> int:
        """Enforce official OpenAPI <=3 total items rule: (1 if note) + len(links) + len(files) <= 3."""
        has_note = 1 if note.strip() else 0
        if has_note and len(note) > MAX_NOTE_CHARS:
            raise ValueError(f"Note exceeds {MAX_NOTE_CHARS} character limit (got {len(note)})")
        if has_note == 0 and not source_links and not attachments:
            raise ValueError("Submission must include at least one of note, links, or files")
        cls.validate_attachment_budget(attachments)
        total_items = has_note + len(source_links) + len(attachments)
        if total_items > MAX_SUBMISSION_ITEMS:
            raise ValueError(
                f"Delphi OpenAPI POST /v1/submissions allows at most {MAX_SUBMISSION_ITEMS} total items "
                f"(note={has_note} + links={len(source_links)} + files={len(attachments)} = {total_items})"
            )
        return total_items

    def package(
        self,
        signal: CandidateSignal,
        wallet_address: str,
        include_attachment: bool = True,
        max_links: int = 1,
        attachment_format: str | None = None,
    ) -> EvidencePacket:
        """Verify, format, and bundle a CandidateSignal into <=3 total items (1 note + 1 link + 1 file)."""
        checksum_wallet = to_checksum_address(wallet_address)
        valid_urls = _validate_https_urls(signal.source_urls)
        note = self.format_objective_note(signal)
        cite_report = self.verifier.verify(signal)
        fact_fp = self.compute_fact_fingerprint(signal)

        attachments: tuple[AttachmentFile, ...] = ()
        if include_attachment:
            attachments = self.build_supporting_attachments(
                signal=signal,
                wallet_address=checksum_wallet,
                cite_report=cite_report,
                fact_fingerprint=fact_fp,
                attachment_format=attachment_format,
            )

        # Reserve slots within <=3 total items: note(1) + links + files <= 3
        allowed_links = max(0, min(max_links, MAX_SUBMISSION_ITEMS - 1 - len(attachments)))
        selected_links = valid_urls[:allowed_links] if allowed_links > 0 else ()
        total_items = self.validate_submission_bundle(note, selected_links, attachments)

        packet_id = f"pkt_{signal.market_id}_{fact_fp[:12]}"
        return EvidencePacket(
            packet_id=packet_id,
            market_id=signal.market_id,
            wallet_address=checksum_wallet,
            explanatory_note=note,
            source_links=selected_links,
            attachments=attachments,
            fact_fingerprint_sha256=fact_fp,
            created_at_utc=_to_utc_z(signal.observed_at_utc),
            cite_check=cite_report,
            total_items=total_items,
        )
