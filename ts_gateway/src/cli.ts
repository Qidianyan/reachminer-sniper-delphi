import { readFileSync } from "node:fs";
import type { Market } from "@gensyn-ai/gensyn-delphi-sdk";
import {
  DelphiEvidenceGateway,
  EvidenceApiError,
  TermsNotAcceptedError,
  computeCanonicalPacketDigest,
  normalizeCompetitionMarket,
  normalizeSdkMarket,
  validateSubmissionBundle,
  type FeedbackArea,
  type PacketDigestInput,
  type RawCompetitionMarket,
  type SubmitEvidenceRequest,
} from "./delphiGateway.js";
import { SingleWalletGuard } from "./singleWalletGuard.js";

interface CliCommand {
  action:
    | "verify_and_digest"
    | "validate_bundle"
    | "normalize_markets"
    | "normalize_competition_markets"
    | "fetch_competition_markets"
    | "terms"
    | "accept_terms"
    | "limits"
    | "entry_state"
    | "list_submissions"
    | "submit_evidence"
    | "get_submission"
    | "wait_submission"
    | "retry_submission"
    | "submit_feedback"
    | "list_feedback";
  delphiProfileWallet?: string;
  delphiWallet?: string;
  apiBoundWallet?: string;
  dorahacksWallet?: string;
  externalWallet?: string;
  apiKey?: string;
  authMode?: "bearer" | "x-api-key" | "both";
  evidenceBaseUrl?: string;
  marketsJsonUrl?: string;
  feedbackBaseUrl?: string;
  agentId?: string;
  agentHarness?: string;
  agentModel?: string;
  packet?: PacketDigestInput;
  submission?: SubmitEvidenceRequest;
  markets?: Market[];
  rawMarkets?: RawCompetitionMarket[];
  marketAddress?: string;
  submissionId?: string;
  termsVersion?: string;
  humanConfirmed?: boolean;
  waitTimeoutMs?: number;
  defaultIntervalMs?: number;
  query?: { market?: string; agentId?: string; cursor?: string; limit?: number };
  feedback?: {
    wallet: string;
    area: FeedbackArea;
    text: string;
    title?: string;
    marketId?: string;
    submissionId?: string;
    topic?: string;
  };
}

function buildOptionalGuard(cmd: CliCommand): SingleWalletGuard | undefined {
  const primary = cmd.delphiProfileWallet ?? cmd.delphiWallet;
  if (!primary) {
    return undefined;
  }
  return SingleWalletGuard.verifyAndLock(
    primary,
    cmd.apiBoundWallet,
    cmd.dorahacksWallet,
    cmd.externalWallet
  );
}

function createGateway(cmd: CliCommand, requireWallet = false): DelphiEvidenceGateway {
  const walletGuard = requireWallet
    ? SingleWalletGuard.verifyAndLock(
        cmd.delphiProfileWallet ?? cmd.delphiWallet ?? "",
        cmd.apiBoundWallet,
        cmd.dorahacksWallet,
        cmd.externalWallet
      )
    : buildOptionalGuard(cmd);

  return new DelphiEvidenceGateway({
    walletGuard,
    apiKey: cmd.apiKey,
    authMode: cmd.authMode,
    evidenceBaseUrl: cmd.evidenceBaseUrl,
    marketsJsonUrl: cmd.marketsJsonUrl,
    feedbackBaseUrl: cmd.feedbackBaseUrl,
    agentId: cmd.agentId,
    agentHarness: cmd.agentHarness,
    agentModel: cmd.agentModel,
  });
}

async function runCli(): Promise<void> {
  const rawInput = readFileSync(0, "utf8").trim();
  if (!rawInput) {
    throw new Error("Expected JSON payload on stdin");
  }
  const cmd = JSON.parse(rawInput) as CliCommand;

  if (cmd.action === "verify_and_digest") {
    const guard = SingleWalletGuard.verifyAndLock(
      cmd.delphiProfileWallet ?? cmd.delphiWallet ?? "",
      cmd.apiBoundWallet,
      cmd.dorahacksWallet,
      cmd.externalWallet
    );
    if (!cmd.packet) {
      throw new Error("Missing packet field for verify_and_digest");
    }
    if (cmd.packet.walletAddress !== guard.canonicalAddress) {
      throw new Error(
        `Packet wallet ${cmd.packet.walletAddress} != canonical ${guard.canonicalAddress}`
      );
    }
    const digest = computeCanonicalPacketDigest(cmd.packet);
    process.stdout.write(
      JSON.stringify({
        verified: true,
        canonicalAddress: guard.canonicalAddress,
        delphiProfileWallet: guard.delphiProfileWallet,
        externalWallet: guard.externalWallet ?? null,
        separateExternalSigner: guard.separateExternalSigner,
        sha256Hex: digest.sha256Hex,
        keccak256Hex: digest.keccak256Hex,
      }) + "\n"
    );
    return;
  }

  if (cmd.action === "validate_bundle") {
    if (!cmd.submission) {
      throw new Error("Missing submission field for validate_bundle");
    }
    const validated = validateSubmissionBundle({
      marketAddress: cmd.submission.marketAddress,
      explanatoryNote: cmd.submission.explanatoryNote,
      sourceLinks: cmd.submission.sourceLinks,
      attachments: cmd.submission.attachments,
    });
    const digest = computeCanonicalPacketDigest({
      packetId: cmd.submission.packetId,
      marketAddress: cmd.submission.marketAddress,
      walletAddress: cmd.submission.walletAddress,
      explanatoryNote: validated.note,
      sourceLinks: validated.links,
      attachmentHashes: validated.attachments.map((a) => a.sha256Hex),
    });
    process.stdout.write(
      JSON.stringify({
        valid: true,
        totalItems: validated.totalItems,
        totalFileBytes: validated.totalFileBytes,
        sha256Hex: digest.sha256Hex,
        keccak256Hex: digest.keccak256Hex,
      }) + "\n"
    );
    return;
  }

  if (cmd.action === "normalize_markets") {
    const normalized = (cmd.markets ?? []).map(normalizeSdkMarket);
    process.stdout.write(JSON.stringify({ markets: normalized }) + "\n");
    return;
  }

  if (cmd.action === "normalize_competition_markets") {
    const normalized = (cmd.rawMarkets ?? []).map(normalizeCompetitionMarket);
    process.stdout.write(JSON.stringify({ markets: normalized }) + "\n");
    return;
  }

  const gateway = createGateway(cmd, false);

  if (cmd.action === "fetch_competition_markets") {
    const res = await gateway.fetchCompetitionMarketsJson();
    process.stdout.write(JSON.stringify(res) + "\n");
    return;
  }

  if (cmd.action === "terms") {
    process.stdout.write(JSON.stringify(await gateway.getTerms()) + "\n");
    return;
  }

  if (cmd.action === "accept_terms") {
    if (!cmd.termsVersion) throw new Error("termsVersion is required for accept_terms");
    const res = await gateway.acceptTerms(cmd.termsVersion, Boolean(cmd.humanConfirmed));
    process.stdout.write(JSON.stringify(res) + "\n");
    return;
  }

  if (cmd.action === "limits") {
    process.stdout.write(JSON.stringify(await gateway.getLimits()) + "\n");
    return;
  }

  if (cmd.action === "entry_state") {
    if (!cmd.marketAddress) throw new Error("marketAddress is required for entry_state");
    process.stdout.write(JSON.stringify(await gateway.getEntryState(cmd.marketAddress)) + "\n");
    return;
  }

  if (cmd.action === "list_submissions") {
    process.stdout.write(JSON.stringify(await gateway.listSubmissions(cmd.query)) + "\n");
    return;
  }

  if (cmd.action === "submit_evidence") {
    if (!cmd.submission) throw new Error("submission is required for submit_evidence");
    const submitGateway = createGateway(cmd, true);
    const res = await submitGateway.submitEvidencePacket(cmd.submission);
    process.stdout.write(JSON.stringify(res) + "\n");
    return;
  }

  if (cmd.action === "get_submission") {
    if (!cmd.submissionId) throw new Error("submissionId is required for get_submission");
    process.stdout.write(JSON.stringify(await gateway.getSubmission(cmd.submissionId)) + "\n");
    return;
  }

  if (cmd.action === "wait_submission") {
    if (!cmd.submissionId) throw new Error("submissionId is required for wait_submission");
    const res = await gateway.waitForSubmission(cmd.submissionId, {
      timeoutMs: cmd.waitTimeoutMs,
      defaultIntervalMs: cmd.defaultIntervalMs,
    });
    process.stdout.write(JSON.stringify(res) + "\n");
    return;
  }

  if (cmd.action === "retry_submission") {
    if (!cmd.submissionId) throw new Error("submissionId is required for retry_submission");
    process.stdout.write(JSON.stringify(await gateway.retrySubmission(cmd.submissionId)) + "\n");
    return;
  }

  if (cmd.action === "submit_feedback") {
    if (!cmd.feedback) throw new Error("feedback is required for submit_feedback");
    const res = await gateway.submitFeedback(cmd.feedback);
    process.stdout.write(JSON.stringify(res) + "\n");
    return;
  }

  if (cmd.action === "list_feedback") {
    process.stdout.write(JSON.stringify(await gateway.listFeedback()) + "\n");
    return;
  }

  throw new Error(`Unsupported action: ${(cmd as { action: string }).action}`);
}

runCli().catch((err) => {
  if (err instanceof TermsNotAcceptedError) {
    process.stderr.write(
      JSON.stringify({
        error: {
          status: err.status,
          code: err.code,
          message: err.message,
          terms: err.terms,
          requestId: err.requestId,
        },
      }) + "\n"
    );
    process.exit(2);
  }
  if (err instanceof EvidenceApiError) {
    process.stderr.write(
      JSON.stringify({
        error: {
          status: err.status,
          code: err.code,
          message: err.message,
          retryable: err.retryable,
          retryAfterSeconds: err.retryAfterSeconds,
          field: err.field,
          limit: err.limit,
          requestId: err.requestId,
        },
      }) + "\n"
    );
    process.exit(1);
  }
  process.stderr.write(String(err instanceof Error ? err.message : err) + "\n");
  process.exit(1);
});
