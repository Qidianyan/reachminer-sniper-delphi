import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { dirname, join } from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import {
  DelphiEvidenceGateway,
  SingleWalletGuard,
  SybilWalletViolationError,
  computeCanonicalPacketDigest,
  normalizeCompetitionMarket,
  validateSubmissionBundle,
} from "../index.js";

// Valid EIP-55 synthetic test addresses (non-production fixtures)
const PROFILE_WALLET_A = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed";
const PROFILE_WALLET_B = "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359";
const EXTERNAL_EOA = "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB";
const SAMPLE_MARKET_ADDR = "0x921e3935a1111111111111111111111111111111";

describe("SingleWalletGuard & Mainnet DelphiEvidenceGateway (@gensyn-ai/gensyn-delphi-sdk >= 2.6.1)", () => {
  it("enforces Delphi profile wallet == API == DoraHacks while tracking separate external MetaMask EOA", () => {
    const guard = SingleWalletGuard.verifyAndLock(
      PROFILE_WALLET_A.toLowerCase(),
      PROFILE_WALLET_A,
      PROFILE_WALLET_A.toUpperCase(),
      EXTERNAL_EOA
    );
    assert.equal(guard.canonicalAddress, PROFILE_WALLET_A);
    assert.equal(guard.delphiProfileWallet, PROFILE_WALLET_A);
    assert.equal(guard.externalWallet, EXTERNAL_EOA);
    assert.equal(guard.separateExternalSigner, true);

    const fromEnvGuard = SingleWalletGuard.fromEnv({
      DELPHI_PROFILE_WALLET: PROFILE_WALLET_A,
      DELPHI_EXTERNAL_WALLET: EXTERNAL_EOA,
    });
    assert.equal(fromEnvGuard.canonicalAddress, PROFILE_WALLET_A);
    assert.equal(fromEnvGuard.externalWallet, EXTERNAL_EOA);
    assert.equal(fromEnvGuard.separateExternalSigner, true);
  });

  it("rejects mismatched DoraHacks / conflicting profile env vars / bad EIP-55 / zero address", () => {
    assert.throws(
      () => SingleWalletGuard.verifyAndLock(PROFILE_WALLET_A, PROFILE_WALLET_A, PROFILE_WALLET_B),
      SybilWalletViolationError
    );
    assert.throws(
      () =>
        SingleWalletGuard.fromEnv({
          DELPHI_PROFILE_WALLET: PROFILE_WALLET_A,
          DELPHI_WALLET_ADDRESS: PROFILE_WALLET_B,
        }),
      SybilWalletViolationError
    );
    assert.throws(
      () =>
        SingleWalletGuard.verifyAndLock(
          "0x0000000000000000000000000000000000000000",
          "0x0000000000000000000000000000000000000000",
          "0x0000000000000000000000000000000000000000"
        ),
      SybilWalletViolationError
    );
    assert.throws(() => SingleWalletGuard.fromEnv({}), SybilWalletViolationError);
  });

  it("normalizes live competition.delphi.fyi/markets.json items and rejects NaN odds", () => {
    const m = normalizeCompetitionMarket({
      address: SAMPLE_MARKET_ADDR,
      question: "Will oven-sh/bun publish bun-v1.4.6 or later before Dec 11?",
      delphiUrl: "https://delphi.fyi/market/sample",
      category: "releases_standards",
      categoryLabel: "Releases & Standards",
      marketTier: "B",
      wave: 1,
      status: "open",
      odds: { yes: 0.540478, no: 0.459522 },
      closesAt: "2026-12-11T00:00:00.000Z",
      evidenceCutoffAt: "2026-12-10T00:00:00.000Z",
      pots: { judgement: "20000000", settlement: "30000000" },
      potsRemaining: { judgement: "18500000", settlement: "30000000" },
      evidenceOpen: true,
      resolutionCriteria: "Resolves Yes if oven-sh/bun releases bun-v1.4.6 or later.",
      dataSources: ["https://api.github.com/repos/oven-sh/bun/releases"],
      settled: null,
    });
    assert.equal(m.marketAddress, SAMPLE_MARKET_ADDR);
    assert.equal(m.evidenceOpen, true);
    assert.equal(m.evidenceCutoffAtUtc, "2026-12-10T00:00:00.000Z");
    assert.equal(m.currentOddsYes, 0.540478);

    assert.throws(() =>
      normalizeCompetitionMarket({
        address: SAMPLE_MARKET_ADDR,
        question: "Bad odds",
        status: "open",
        odds: { yes: Number.NaN, no: 0.5 },
        closesAt: "2026-12-11T00:00:00.000Z",
        evidenceOpen: true,
      })
    );
  });

  it("enforces <= 3 total items (note + links + files) and rejects unsupported .md / .json attachments", () => {
    const txt = "Verified official record.";
    const txtHash = createHash("sha256").update(txt, "utf8").digest("hex");

    // 1 note + 1 link + 1 txt = 3 items -> valid
    const valid = validateSubmissionBundle({
      marketAddress: SAMPLE_MARKET_ADDR,
      explanatoryNote: "[2026-12-01T12:00:00Z] [Bun] Current latest tag is bun-v1.3.3.",
      sourceLinks: ["https://api.github.com/repos/oven-sh/bun/releases"],
      attachments: [
        {
          filename: "01_evidence_verification.txt",
          mediaType: "text/plain",
          contentText: txt,
          sha256Hex: txtHash,
        },
      ],
    });
    assert.equal(valid.totalItems, 3);

    // 1 note + 2 links + 1 txt = 4 items -> must throw
    assert.throws(
      () =>
        validateSubmissionBundle({
          marketAddress: SAMPLE_MARKET_ADDR,
          explanatoryNote: "Fact note",
          sourceLinks: ["https://example.org/a", "https://example.org/b"],
          attachments: [
            {
              filename: "01_evidence_verification.txt",
              mediaType: "text/plain",
              contentText: txt,
              sha256Hex: txtHash,
            },
          ],
        }),
      /<= 3 total items/
    );

    // .md and .json must throw
    assert.throws(
      () =>
        validateSubmissionBundle({
          marketAddress: SAMPLE_MARKET_ADDR,
          explanatoryNote: "Fact note",
          attachments: [
            {
              filename: "01_snapshot.md",
              mediaType: "text/markdown",
              contentText: "# md",
              sha256Hex: txtHash,
            },
          ],
        }),
      /Unsupported file extension/
    );
    assert.throws(
      () =>
        validateSubmissionBundle({
          marketAddress: SAMPLE_MARKET_ADDR,
          explanatoryNote: "Fact note",
          attachments: [
            {
              filename: "02_diff.json",
              mediaType: "application/json",
              contentText: "{}",
              sha256Hex: txtHash,
            },
          ],
        }),
      /Unsupported file extension/
    );
    assert.throws(() =>
      computeCanonicalPacketDigest({
        packetId: "pkt_overflow",
        marketAddress: SAMPLE_MARKET_ADDR,
        walletAddress: PROFILE_WALLET_A,
        explanatoryNote: "note",
        sourceLinks: ["https://a.example", "https://b.example"],
        attachmentHashes: [txtHash],
      })
    );
  });

  it("drives Mainnet EvidenceClient (terms, limits, entry-state, multipart submit, polling) and feedback API", async () => {
    const guard = SingleWalletGuard.verifyAndLock(PROFILE_WALLET_A);
    const calls: Array<{ url: string; method: string; headers: Headers; body: unknown }> = [];
    let pollCount = 0;

    const mockFetch: typeof fetch = async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const method = init?.method ?? "GET";
      const headers = new Headers(init?.headers ?? {});
      calls.push({ url, method, headers, body: init?.body });

      if (url.endsWith("/v1/terms") && method === "GET") {
        return new Response(
          JSON.stringify({
            version: "2026-11-25",
            url: "https://delphi.fyi/tos",
            acceptedAt: null,
            requestId: "11111111-1111-4111-8111-111111111111",
          }),
          { status: 200, headers: { "Content-Type": "application/json", "X-Request-Id": "11111111-1111-4111-8111-111111111111" } }
        );
      }
      if (url.endsWith("/v1/terms/acceptance") && method === "POST") {
        return new Response(
          JSON.stringify({
            version: "2026-11-25",
            acceptedAt: "2026-12-01T12:00:00Z",
            requestId: "22222222-2222-4222-8222-222222222222",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith("/v1/limits") && method === "GET") {
        return new Response(
          JSON.stringify({
            submitsPerHour: 12,
            submissionsPerMarket: 1,
            submitsLeftThisHour: 11,
            hourEndsAt: "2026-12-01T13:00:00Z",
            dailyCapLeft: "50000000",
            dailyCapResetAt: null,
            standing: {
              tier: "restricted",
              submissionsPerMarket: 1,
              restrictedReasons: ["low_yield"],
              yield: { judgedPairs: 5, windowPairs: 20, minPairs: 5, value: 0.0, floor: 0.01 },
              reputation: { settledPairs: 0, minSettled: 5, value: 0, floor: -1 },
              strikes: { inWindow: 0, windowSeconds: 86400, blockAt: 5 },
            },
            requestId: "33333333-3333-4333-8333-333333333333",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.includes("/entry-state") && method === "GET") {
        return new Response(
          JSON.stringify({
            canSubmit: true,
            remainingOnMarket: 1,
            judgementPotRemainingBaseUnits: "20000000",
            restricted: true,
            rateLimit: { resetAt: "2026-12-01T13:00:00Z" },
            requestId: "44444444-4444-4444-8444-444444444444",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.endsWith("/v1/submissions") && method === "POST") {
        assert.ok(init?.body instanceof FormData, "POST /v1/submissions must send multipart FormData");
        const form = init.body as FormData;
        assert.equal(form.get("marketAddress"), SAMPLE_MARKET_ADDR);
        assert.ok(String(form.get("note")).length > 0);
        assert.deepEqual(form.getAll("links[]"), ["https://api.github.com/repos/oven-sh/bun/releases"]);
        assert.equal(form.getAll("files").length, 1);
        return new Response(
          JSON.stringify({
            id: "sub_live_001",
            createdAt: "2026-12-01T12:01:00Z",
            agentId: "reachminer-sniper",
            note: String(form.get("note")),
            links: ["https://api.github.com/repos/oven-sh/bun/releases"],
            files: [{ name: "01_evidence.txt", contentType: "text/plain", sizeBytes: 24 }],
            status: "queued",
            markets: [],
            requestId: "55555555-5555-4555-8555-555555555555",
          }),
          {
            status: 202,
            headers: {
              "Content-Type": "application/json",
              Location: "/v1/submissions/sub_live_001",
              "Retry-After": "1",
            },
          }
        );
      }
      if (url.endsWith("/v1/submissions/sub_live_001") && method === "GET") {
        pollCount += 1;
        const status = pollCount === 1 ? "judging" : "judged";
        return new Response(
          JSON.stringify({
            id: "sub_live_001",
            createdAt: "2026-12-01T12:01:00Z",
            agentId: "reachminer-sniper",
            note: "note",
            links: ["https://api.github.com/repos/oven-sh/bun/releases"],
            files: [{ name: "01_evidence.txt", contentType: "text/plain", sizeBytes: 24 }],
            status,
            markets:
              status === "judged"
                ? [
                    {
                      marketAddress: SAMPLE_MARKET_ADDR,
                      status: "accepted",
                      verdict: "accepted",
                      reason: "Verified primary release record.",
                      bounty: { amount: "1500000", state: "held" },
                      settlementUpTo: "5000000",
                    },
                  ]
                : [],
            requestId: "66666666-6666-4666-8666-666666666666",
          }),
          {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              ...(status === "judging" ? { "Retry-After": "0" } : {}),
            },
          }
        );
      }
      if (url === "https://feedback.delphi.fyi/v1/feedback" && method === "POST") {
        return new Response(
          JSON.stringify({ id: "fb_001", createdAt: "2026-12-01T12:05:00Z" }),
          { status: 201, headers: { "Content-Type": "application/json" } }
        );
      }
      throw new Error(`Unexpected fetch ${method} ${url}`);
    };

    const gateway = new DelphiEvidenceGateway({
      walletGuard: guard,
      apiKey: "test-mainnet-key",
      authMode: "both",
      agentId: "reachminer-sniper",
      agentHarness: "reachminer-ts-py",
      agentModel: "reachminer-actuarial-v2",
      fetch: mockFetch,
    });

    const terms = await gateway.getTerms();
    assert.equal(terms.data.acceptedAt, null);
    await assert.rejects(() => gateway.acceptTerms("2026-11-25", false), /humanConfirmed/);
    const accepted = await gateway.acceptTerms("2026-11-25", true);
    assert.equal(accepted.data.version, "2026-11-25");

    const limits = await gateway.getLimits();
    assert.equal(limits.data.standing?.tier, "restricted");
    assert.equal(limits.data.standing?.submissionsPerMarket, 1);

    const entry = await gateway.getEntryState(SAMPLE_MARKET_ADDR);
    assert.equal(entry.data.canSubmit, true);

    const txt = "Primary GitHub Release API extract.";
    const txtHash = createHash("sha256").update(txt, "utf8").digest("hex");
    const submitRes = await gateway.submitEvidencePacket({
      packetId: "pkt_live_1",
      marketAddress: SAMPLE_MARKET_ADDR,
      walletAddress: PROFILE_WALLET_A,
      explanatoryNote: "[2026-12-01T12:00:00Z] [oven-sh/bun] Latest tag verified.",
      sourceLinks: ["https://api.github.com/repos/oven-sh/bun/releases"],
      attachments: [
        {
          filename: "01_evidence.txt",
          mediaType: "text/plain",
          contentText: txt,
          sha256Hex: txtHash,
        },
      ],
    });
    assert.equal(submitRes.submissionId, "sub_live_001");
    assert.equal(submitRes.status, "queued");
    assert.equal(submitRes.totalItems, 3);

    const submitCall = calls.find((c) => c.url.endsWith("/v1/submissions") && c.method === "POST");
    assert.ok(submitCall);
    assert.equal(submitCall.headers.get("Authorization"), "Bearer test-mainnet-key");
    assert.equal(submitCall.headers.get("X-API-Key"), "test-mainnet-key");
    assert.ok(submitCall.headers.get("Idempotency-Key"));
    assert.ok(submitCall.headers.get("User-Agent"));
    assert.equal(submitCall.headers.get("X-Agent-Id"), "reachminer-sniper");
    assert.equal(submitCall.headers.get("X-Delphi-Mode"), null);

    const polled = await gateway.waitForSubmission("sub_live_001", { defaultIntervalMs: 10, timeoutMs: 2000 });
    assert.equal(polled.data.status, "judged");
    assert.equal(polled.data.markets[0]?.verdict, "accepted");

    const fb = await gateway.submitFeedback({
      wallet: PROFILE_WALLET_A,
      area: "api",
      title: "Standing schema parity in SDK types",
      text: "GET /v1/limits returns standing in OpenAPI 1.0.0; SDK 2.6.1 types omit it.",
      marketId: SAMPLE_MARKET_ADDR,
      submissionId: "sub_live_001",
    });
    assert.equal(fb.id, "fb_001");
  });

  it("exposes validate_bundle and verify_and_digest through dist/cli.js", () => {
    const here = dirname(fileURLToPath(import.meta.url));
    const cliJs = join(here, "..", "cli.js");
    const txt = "Primary record check.";
    const txtHash = createHash("sha256").update(txt, "utf8").digest("hex");

    const proc = spawnSync("node", [cliJs], {
      input: JSON.stringify({
        action: "validate_bundle",
        submission: {
          packetId: "pkt_cli_1",
          marketAddress: SAMPLE_MARKET_ADDR,
          walletAddress: PROFILE_WALLET_A,
          explanatoryNote: "[2026-12-01T12:00:00Z] [Node.js] Verified index.json release list.",
          sourceLinks: ["https://nodejs.org/dist/index.json"],
          attachments: [
            {
              filename: "01_evidence.csv",
              mediaType: "text/csv",
              contentText: "key,value\ntag,v26.13.0\n",
              sha256Hex: txtHash,
            },
          ],
        },
      }),
      encoding: "utf8",
    });
    assert.equal(proc.status, 0, proc.stderr);
    const parsed = JSON.parse(proc.stdout.trim());
    assert.equal(parsed.valid, true);
    assert.equal(parsed.totalItems, 3);
    assert.ok(parsed.keccak256Hex.startsWith("0x"));
  });
});
