"""PrimarySensor: Live competition.delphi.fyi/markets.json Fetcher & Multi-Category Primary Source Probes."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

from .models import CandidateSignal, DelphiMarket

COMPETITION_MARKETS_URL = "https://competition.delphi.fyi/markets.json"
DEFAULT_USER_AGENT = "ReachMiner-Sniper/2.0 (+https://delphi.fyi)"


def _parse_iso_utc(raw: str | None, fallback: datetime | None = None) -> datetime:
    if not raw or not str(raw).strip():
        return fallback or datetime.now(timezone.utc)
    dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _http_get_with_latency(
    url: str,
    timeout_sec: float = 12.0,
    accept: str = "application/json,text/html;q=0.9,*/*;q=0.8",
    user_agent: str = DEFAULT_USER_AGENT,
) -> tuple[int, str, float]:
    """Fetch URL with explicit User-Agent and curl fallback for macOS Python TLS EOF edge cases."""
    t0 = time.perf_counter()
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": user_agent,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return int(resp.status), body, latency_ms
    except (urllib.error.URLError, OSError):
        # Fallback to system curl (handles HTTP/2 & LibreSSL TLS servers cleanly on macOS)
        t1 = time.perf_counter()
        proc = subprocess.run(
            [
                "curl",
                "-fsSL",
                "--max-time",
                str(int(max(2, timeout_sec))),
                "-A",
                user_agent,
                "-H",
                f"Accept: {accept}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec + 2.0,
            check=True,
        )
        latency_ms = round((time.perf_counter() - t1) * 1000.0, 2)
        return 200, proc.stdout, latency_ms


def _infer_sensor_type(market_raw: dict[str, Any]) -> str:
    sources_joined = " ".join(str(s) for s in (market_raw.get("dataSources") or [])).lower()
    cat = str(market_raw.get("category") or "").lower()
    if "api.github.com" in sources_joined or "github.com" in sources_joined:
        return "github_release"
    if "nodejs.org/dist/index.json" in sources_joined or "api.php" in sources_joined:
        return "official_api"
    if "pegelonline" in sources_joined or "weather.gov" in sources_joined or cat == "weather_energy_crops":
        return "hydrology_weather_api"
    if "datatracker.ietf.org" in sources_joined or "go.dev" in sources_joined or cat == "releases_standards":
        return "standards_tracker"
    if cat == "official_statistics":
        return "official_statistics_feed"
    if cat == "votes_government":
        return "parliament_api"
    return "general_web"


def parse_competition_markets_json(raw_items: list[dict[str, Any]]) -> list[DelphiMarket]:
    """Parse raw JSON array from https://competition.delphi.fyi/markets.json into DelphiMarket models."""
    markets: list[DelphiMarket] = []
    for item in raw_items:
        addr = str(item.get("address") or "").strip()
        if not addr:
            continue
        odds = item.get("odds") or {}
        yes_prob = float(odds.get("yes", 0.5))
        closes_at = _parse_iso_utc(item.get("closesAt"))
        cutoff_at = _parse_iso_utc(item.get("evidenceCutoffAt"), fallback=closes_at)
        pots = item.get("pots") or {}
        pots_rem = item.get("potsRemaining") or pots
        judgement_rem = float(pots_rem.get("judgement", 0) or 0) / 1e6
        settlement_pot = float(pots.get("settlement", 0) or 0) / 1e6

        markets.append(
            DelphiMarket(
                market_id=addr,
                question=str(item.get("question") or ""),
                category=str(item.get("category") or "general"),
                current_probability=yes_prob,
                resolution_time=closes_at,
                liquidity_beta_base=100.0,
                accumulated_evidence_quality=0.0,
                last_evidence_updated_at=_parse_iso_utc(item.get("listedAt"), fallback=None)
                if item.get("listedAt")
                else None,
                primary_sensor_type=_infer_sensor_type(item),
                primary_sensor_target=str((item.get("dataSources") or [""])[0]),
                status=str(item.get("status") or "open").upper(),
                evidence_cutoff_at=cutoff_at,
                evidence_open=bool(item.get("evidenceOpen", False)),
                resolution_criteria=str(item.get("resolutionCriteria") or ""),
                data_sources=tuple(str(u) for u in (item.get("dataSources") or []) if str(u).strip()),
                delphi_url=str(item.get("delphiUrl") or ""),
                market_tier=str(item.get("marketTier") or "B"),
                wave=int(item.get("wave") or 1),
                judgement_pot_remaining_usdc=round(judgement_rem, 6),
                settlement_pot_usdc=round(settlement_pot, 6),
            )
        )
    return markets


class PrimarySourceSensor:
    """Fetches live competition.delphi.fyi/markets.json and real primary authoritative sources."""

    def __init__(self, user_agent: str = DEFAULT_USER_AGENT) -> None:
        self.user_agent = user_agent

    def fetch_competition_markets(
        self,
        markets_url: str = COMPETITION_MARKETS_URL,
        timeout_sec: float = 12.0,
        cache_path: str | Path | None = None,
    ) -> tuple[list[DelphiMarket], datetime, float]:
        """Fetch and parse live https://competition.delphi.fyi/markets.json."""
        _, raw_text, latency_ms = _http_get_with_latency(
            markets_url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        raw_items = json.loads(raw_text)
        if cache_path is not None:
            out = Path(cache_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(raw_text, encoding="utf-8")
        return parse_competition_markets_json(raw_items), datetime.now(timezone.utc), latency_ms

    def fetch_github_latest_release(
        self,
        repo_slug: str,
        market_id: str,
        direction: int = 1,
        timeout_sec: float = 10.0,
        criteria_bearing: str = "",
    ) -> tuple[CandidateSignal, float]:
        """Fetch live latest release metadata directly from GitHub REST API v3."""
        clean_slug = repo_slug.strip().strip("/")
        api_url = f"https://api.github.com/repos/{clean_slug}/releases/latest"
        _, raw_body, latency_ms = _http_get_with_latency(
            api_url,
            timeout_sec=timeout_sec,
            accept="application/vnd.github+json",
            user_agent=self.user_agent,
        )
        payload: dict[str, Any] = json.loads(raw_body)

        tag_name = str(payload.get("tag_name", "")).strip()
        published_at_str = str(payload.get("published_at", "")).strip()
        html_url = str(payload.get("html_url", f"https://github.com/{clean_slug}/releases")).strip()
        release_name = str(payload.get("name") or tag_name).strip()
        body_excerpt = " ".join(str(payload.get("body") or release_name).split())[:220]
        published_dt = _parse_iso_utc(published_at_str)

        raw_snapshot = (
            f"GitHub Official Release Record | Repository: {clean_slug}\n"
            f"Tag: {tag_name} | Title: {release_name} | Published: {published_at_str}\n"
            f"Prerelease: {bool(payload.get('prerelease', False))} | Excerpt: {body_excerpt}"
        )
        quote = f"Tag: {tag_name} | Title: {release_name} | Published: {published_at_str}"
        quant_fact = f"Latest GitHub release tag is {tag_name} published {published_dt.strftime('%Y-%m-%d')}"

        sig = CandidateSignal(
            signal_id=f"live_gh_{clean_slug.replace('/', '_')}_{tag_name}",
            market_id=market_id,
            observed_at_utc=published_dt,
            authoritative_entity=f"GitHub Maintainers ({clean_slug})",
            quantitative_fact=quant_fact,
            verbatim_quote=quote,
            source_urls=(html_url, api_url),
            raw_source_text=raw_snapshot,
            structured_diff_payload={
                "repository": clean_slug,
                "tag_name": tag_name,
                "release_title": release_name,
                "published_at": published_at_str,
                "prerelease": bool(payload.get("prerelease", False)),
            },
            direction=direction,
            authority_tier=0.96,
            corroborating_sources_count=2,
            criteria_bearing=criteria_bearing,
        )
        return sig, latency_ms

    def fetch_nodejs_v26_status(
        self,
        market: DelphiMarket,
        timeout_sec: float = 12.0,
    ) -> tuple[CandidateSignal, float]:
        """Probe official https://nodejs.org/dist/index.json for Node.js v26.14.0+ release record."""
        url = "https://nodejs.org/dist/index.json"
        _, raw_text, latency_ms = _http_get_with_latency(
            url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        entries = json.loads(raw_text)
        v26_entries = [e for e in entries if str(e.get("version", "")).startswith("v26.")]
        if not v26_entries:
            raise RuntimeError("No v26.x entries found in nodejs.org/dist/index.json")
        latest = v26_entries[0]
        version = str(latest["version"])
        rel_date = str(latest["date"])
        obs_dt = _parse_iso_utc(f"{rel_date}T00:00:00Z")

        # Parse semantic minor version for v26.14.0+ resolution criterion
        m = re.match(r"^v26\.(\d+)\.(\d+)", version)
        meets_target = bool(m and (int(m.group(1)) > 14 or (int(m.group(1)) == 14 and int(m.group(2)) >= 0)))
        direction = 1 if meets_target else -1

        raw_snapshot = (
            f"Node.js Official Distribution Index (nodejs.org/dist/index.json)\n"
            f"Latest v26 entry: version={version}, date={rel_date}, npm={latest.get('npm')}, v8={latest.get('v8')}\n"
            f"Criterion check (>= v26.14.0 on or before 2026-12-11): satisfied={meets_target}"
        )
        quote = f"Latest v26 entry: version={version}, date={rel_date}"
        fact = f"Official nodejs.org index lists {version} with release date {rel_date}"
        bearing = (
            f"Directly satisfies resolution criterion requiring {version} (>= v26.14.0) listed on or before 2026-12-11"
            if meets_target
            else f"Latest listed v26.x release is {version} on {rel_date}; v26.14.0 not yet published"
        )
        return (
            CandidateSignal(
                signal_id=f"live_nodejs_{version}_{rel_date}",
                market_id=market.market_id,
                observed_at_utc=obs_dt,
                authoritative_entity="Node.js Release Distribution Index (nodejs.org)",
                quantitative_fact=fact,
                verbatim_quote=quote,
                source_urls=(url, "https://nodejs.org/en/download/releases"),
                raw_source_text=raw_snapshot,
                structured_diff_payload={
                    "latest_v26_version": version,
                    "release_date": rel_date,
                    "meets_v26_14_0": meets_target,
                },
                direction=direction,
                authority_tier=0.99,
                corroborating_sources_count=2,
                criteria_bearing=bearing,
            ),
            latency_ms,
        )

    def fetch_go_release_status(
        self,
        market: DelphiMarket,
        timeout_sec: float = 12.0,
    ) -> tuple[CandidateSignal, float]:
        """Probe official https://go.dev/dl/?mode=json for Go 1.27.x release status."""
        url = "https://go.dev/dl/?mode=json"
        _, raw_text, latency_ms = _http_get_with_latency(
            url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        entries = json.loads(raw_text)
        versions = [str(e.get("version", "")) for e in entries if e.get("version")]
        latest_ver = versions[0] if versions else "unknown"
        has_1275 = any(v == "go1.27.5" or v.startswith("go1.27.5") for v in versions)
        now_utc = datetime.now(timezone.utc)
        obs_str = now_utc.strftime("%Y-%m-%d")
        direction = 1 if has_1275 else -1

        raw_snapshot = (
            f"Go Official Download JSON Feed (go.dev/dl/?mode=json) | Checked {obs_str}\n"
            f"Current top stable version: {latest_ver} | go1.27.5 present: {has_1275}\n"
            f"Listed stable versions: {', '.join(versions[:4])}"
        )
        quote = f"Current top stable version: {latest_ver} | go1.27.5 present: {has_1275}"
        fact = f"Official go.dev feed lists {latest_ver} as latest stable release on {obs_str}; go1.27.5 is {'listed' if has_1275 else 'not yet listed'}"
        bearing = (
            "go1.27.5 appears on official go.dev release feed before 2026-12-08 23:59 UTC."
            if has_1275
            else f"As of {obs_str}, go.dev/dl/?mode=json stops at {latest_ver}; go1.27.5 has not been issued."
        )
        return (
            CandidateSignal(
                signal_id=f"live_gorelease_{latest_ver}_{obs_str}",
                market_id=market.market_id,
                observed_at_utc=now_utc,
                authoritative_entity="Go Project Official Release Feed (go.dev)",
                quantitative_fact=fact,
                verbatim_quote=quote,
                source_urls=("https://go.dev/doc/devel/release", url),
                raw_source_text=raw_snapshot,
                structured_diff_payload={
                    "latest_stable": latest_ver,
                    "go1_27_5_present": has_1275,
                    "checked_date": obs_str,
                },
                direction=direction,
                authority_tier=0.95,
                corroborating_sources_count=2,
                criteria_bearing=bearing,
            ),
            latency_ms,
        )

    def fetch_wikipedia_siteinfo(
        self,
        market: DelphiMarket,
        timeout_sec: float = 12.0,
    ) -> tuple[CandidateSignal, float]:
        """Probe MediaWiki Siteinfo API for English Wikipedia article count vs 7,275,500 target."""
        url = "https://en.wikipedia.org/w/api.php?action=query&meta=siteinfo&siprop=statistics&format=json"
        _, raw_text, latency_ms = _http_get_with_latency(
            url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        stats = json.loads(raw_text)["query"]["statistics"]
        articles = int(stats["articles"])
        target = 7_275_500
        remaining = target - articles
        now_utc = datetime.now(timezone.utc)
        target_dt = _parse_iso_utc("2026-12-10T12:00:00Z")
        days_left = max(0.25, (target_dt - now_utc).total_seconds() / 86400.0)
        req_per_day = round(remaining / days_left, 1)
        direction = 1 if (remaining <= 0 or req_per_day <= 650.0) else -1
        checked_date = now_utc.strftime("%Y-%m-%d")

        raw_snapshot = (
            f"English Wikipedia Siteinfo Statistics API | Checked {checked_date}\n"
            f"Current articles={articles} | Target threshold={target} | Remaining delta={remaining} articles\n"
            f"Days to 2026-12-10 target={days_left:.2f} | Required daily net gain={req_per_day} articles/day"
        )
        quote = f"Current articles={articles} | Target threshold={target} | Remaining delta={remaining} articles"
        fact = f"English Wikipedia reports {articles} articles on {checked_date}, requiring {remaining} additional articles ({req_per_day} per day) to reach {target}"
        bearing = "Quantifies exact arithmetic gap and required daily growth rate toward the 2026-12-10 12:00 UTC threshold."
        return (
            CandidateSignal(
                signal_id=f"live_wiki_articles_{articles}",
                market_id=market.market_id,
                observed_at_utc=now_utc,
                authoritative_entity="Wikimedia Siteinfo API (en.wikipedia.org)",
                quantitative_fact=fact,
                verbatim_quote=quote,
                source_urls=(url, "https://en.wikipedia.org/wiki/Special:Statistics"),
                raw_source_text=raw_snapshot,
                structured_diff_payload={
                    "articles": articles,
                    "target_articles": target,
                    "remaining_articles": remaining,
                    "required_per_day": req_per_day,
                },
                direction=direction,
                authority_tier=0.94,
                corroborating_sources_count=2,
                criteria_bearing=bearing,
            ),
            latency_ms,
        )

    def fetch_kaub_rhine_gauge(
        self,
        market: DelphiMarket,
        timeout_sec: float = 12.0,
    ) -> tuple[CandidateSignal, float]:
        """Probe WSV PEGELONLINE REST API for Rhine Kaub water level (cm) vs 115 cm cutoff."""
        url = "https://pegelonline.wsv.de/webservices/rest-api/v2/stations/1d26e504-7f9e-480a-b52c-5932be6549ab/W/measurements.json"
        _, raw_text, latency_ms = _http_get_with_latency(
            url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        series = json.loads(raw_text)
        if not series:
            raise RuntimeError("Empty WSV Pegelonline measurements array")
        latest = series[-1]
        val_cm = float(latest["value"])
        ts_dt = _parse_iso_utc(str(latest["timestamp"]))
        # Compute 24h delta if enough 15-min readings exist
        lookback_idx = max(0, len(series) - 97)
        prev_val_cm = float(series[lookback_idx]["value"])
        delta_24h = round(val_cm - prev_val_cm, 1)
        margin_cm = round(val_cm - 115.0, 1)
        direction = 1 if val_cm > 115.0 else -1

        raw_snapshot = (
            f"WSV PEGELONLINE Gauge 25700100 (Rhine at Kaub)\n"
            f"Latest measurement: {val_cm:.1f} cm at {ts_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
            f"24h change: {delta_24h:+.1f} cm | Reference market threshold: 115 cm (margin {margin_cm:+.1f} cm)"
        )
        quote = f"Latest measurement: {val_cm:.1f} cm at {ts_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        fact = f"Rhine gauge at Kaub measured {val_cm:.1f} cm (24h delta {delta_24h:+.1f} cm) on {ts_dt.strftime('%Y-%m-%d')}"
        bearing = f"Reading is {margin_cm:+.1f} cm relative to the 115 cm Dec 3 12:00 UTC market threshold."
        return (
            CandidateSignal(
                signal_id=f"live_kaub_{int(ts_dt.timestamp())}",
                market_id=market.market_id,
                observed_at_utc=ts_dt,
                authoritative_entity="WSV PEGELONLINE (Kaub Station 25700100)",
                quantitative_fact=fact,
                verbatim_quote=quote,
                source_urls=(url, "https://pegelonline.wsv.de/gast/pegelinformationen?gewaesser=RHEIN&pegel=KAUB"),
                raw_source_text=raw_snapshot,
                structured_diff_payload={
                    "latest_cm": val_cm,
                    "delta_24h_cm": delta_24h,
                    "threshold_cm": 115.0,
                    "margin_cm": margin_cm,
                },
                direction=direction,
                authority_tier=0.95,
                corroborating_sources_count=2,
                criteria_bearing=bearing,
            ),
            latency_ms,
        )

    def fetch_ietf_ballot_status(
        self,
        market: DelphiMarket,
        timeout_sec: float = 12.0,
    ) -> tuple[CandidateSignal, float]:
        """Probe IETF Datatracker API & ballot state for draft-ietf-mpls-mna-ioam."""
        api_url = "https://datatracker.ietf.org/api/v1/doc/document/draft-ietf-mpls-mna-ioam/?format=json"
        ballot_url = "https://datatracker.ietf.org/doc/draft-ietf-mpls-mna-ioam/"
        _, raw_api, lat1 = _http_get_with_latency(
            api_url, timeout_sec=timeout_sec, accept="application/json", user_agent=self.user_agent
        )
        doc = json.loads(raw_api)
        _, ballot_html, lat2 = _http_get_with_latency(
            "https://datatracker.ietf.org/doc/draft-ietf-mpls-mna-ioam/ballot/",
            timeout_sec=timeout_sec,
            accept="text/html",
            user_agent=self.user_agent,
        )
        rev = str(doc.get("rev") or "")
        doc_time = _parse_iso_utc(str(doc.get("time") or ""))
        discuss_count = len(re.findall(r"\bDiscuss\b", ballot_html))
        # Also detect structured ballot badge occurrences
        has_active_discuss = bool(
            re.search(r"badge[^>]*>\s*Discuss\s*<", ballot_html, flags=re.IGNORECASE)
        )
        direction = 1 if has_active_discuss else -1
        obs_dt = datetime.now(timezone.utc)

        raw_snapshot = (
            f"IETF Datatracker Document & Ballot Record | draft-ietf-mpls-mna-ioam\n"
            f"Revision: {rev} | Last Doc Timestamp: {doc_time.strftime('%Y-%m-%dT%H:%M:%SZ')} | "
            f"Active IESG DISCUSS badge detected: {has_active_discuss} (ballot mentions={discuss_count})"
        )
        quote = f"Revision: {rev} | Last Doc Timestamp: {doc_time.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        fact = f"IETF Datatracker shows draft-ietf-mpls-mna-ioam at revision {rev} with active IESG DISCUSS badge={has_active_discuss} on {obs_dt.strftime('%Y-%m-%d')}"
        bearing = "Checks authoritative IESG ballot table on datatracker.ietf.org for recorded DISCUSS positions."
        return (
            CandidateSignal(
                signal_id=f"live_ietf_mna_ioam_rev{rev}",
                market_id=market.market_id,
                observed_at_utc=obs_dt,
                authoritative_entity="IETF Datatracker (datatracker.ietf.org)",
                quantitative_fact=fact,
                verbatim_quote=quote,
                source_urls=(ballot_url, api_url),
                raw_source_text=raw_snapshot,
                structured_diff_payload={
                    "revision": rev,
                    "has_active_discuss": has_active_discuss,
                    "discuss_mentions": discuss_count,
                },
                direction=direction,
                authority_tier=0.96,
                corroborating_sources_count=2,
                criteria_bearing=bearing,
            ),
            round(lat1 + lat2, 2),
        )

    def probe_live_markets(
        self,
        markets: list[DelphiMarket],
        timeout_sec: float = 12.0,
    ) -> tuple[list[CandidateSignal], list[dict[str, Any]]]:
        """Mine genuine verifiable primary signals across open competition markets and log real HTTP telemetry."""
        signals: list[CandidateSignal] = []
        telemetry_events: list[dict[str, Any]] = []

        for mkt in markets:
            if not mkt.evidence_open or mkt.status.upper() != "OPEN":
                continue
            q_low = mkt.question.lower()
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                if "nodejs.org/dist/index.json" in q_low:
                    sig, lat = self.fetch_nodejs_v26_status(mkt, timeout_sec=timeout_sec)
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://nodejs.org/dist/index.json", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
                elif "oven-sh/bun" in q_low:
                    sig, lat = self.fetch_github_latest_release(
                        "oven-sh/bun",
                        mkt.market_id,
                        direction=-1,
                        timeout_sec=timeout_sec,
                        criteria_bearing="Checks whether oven-sh/bun has tagged bun-v1.4.6 or later after Nov 28, 2026.",
                    )
                    # Determine direction dynamically from parsed tag_name
                    tag = str(sig.structured_diff_payload.get("tag_name", ""))
                    m_ver = re.search(r"(\d+)\.(\d+)\.(\d+)", tag)
                    meets = bool(
                        m_ver
                        and (int(m_ver.group(1)), int(m_ver.group(2)), int(m_ver.group(3))) >= (1, 4, 6)
                    )
                    sig = CandidateSignal(
                        signal_id=sig.signal_id,
                        market_id=sig.market_id,
                        observed_at_utc=sig.observed_at_utc,
                        authoritative_entity=sig.authoritative_entity,
                        quantitative_fact=sig.quantitative_fact,
                        verbatim_quote=sig.verbatim_quote,
                        source_urls=sig.source_urls,
                        raw_source_text=sig.raw_source_text,
                        structured_diff_payload={**sig.structured_diff_payload, "meets_bun_v1_4_6": meets},
                        direction=1 if meets else -1,
                        authority_tier=sig.authority_tier,
                        corroborating_sources_count=sig.corroborating_sources_count,
                        criteria_bearing=sig.criteria_bearing,
                    )
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://api.github.com/repos/oven-sh/bun/releases/latest", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
                elif "go 1.27.5" in q_low:
                    sig, lat = self.fetch_go_release_status(mkt, timeout_sec=timeout_sec)
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://go.dev/dl/?mode=json", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
                elif "wikipedia siteinfo api" in q_low:
                    sig, lat = self.fetch_wikipedia_siteinfo(mkt, timeout_sec=timeout_sec)
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://en.wikipedia.org/w/api.php?action=query&meta=siteinfo", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
                elif "rhine water level at kaub" in q_low:
                    sig, lat = self.fetch_kaub_rhine_gauge(mkt, timeout_sec=timeout_sec)
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://pegelonline.wsv.de/webservices/rest-api/v2/stations/kaub", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
                elif "draft-ietf-mpls-mna-ioam" in q_low:
                    sig, lat = self.fetch_ietf_ballot_status(mkt, timeout_sec=timeout_sec)
                    signals.append(sig)
                    telemetry_events.append(
                        {"endpoint": "https://datatracker.ietf.org/api/v1/doc/document/draft-ietf-mpls-mna-ioam/", "status": 200, "latency_ms": lat, "market_id": mkt.market_id, "recorded_at_utc": now_str}
                    )
            except Exception as exc:
                telemetry_events.append(
                    {
                        "endpoint": mkt.primary_sensor_target or mkt.market_id,
                        "status": 502,
                        "latency_ms": 0.0,
                        "market_id": mkt.market_id,
                        "error": str(exc)[:180],
                        "recorded_at_utc": now_str,
                    }
                )
        return signals, telemetry_events
