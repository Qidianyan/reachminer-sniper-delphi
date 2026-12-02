import { createHash, randomUUID } from "node:crypto";
import { performance } from "node:perf_hooks";
import {
  DelphiClient,
  EvidenceApiError,
  EvidenceClient,
  TermsNotAcceptedError,
  type DelphiClientConfig,
  type EntryState,
  type EvidenceLimits,
  type EvidenceMeta,
  type EvidenceResult,
  type EvidenceTerms,
  type ListMarketsParams,
  type Market,
  type Network,
  type Submission,
  type SubmissionSummary,
  type TermsAcceptance,
} from "@gensyn-ai/gensyn-delphi-sdk";
import { keccak256, stringToBytes, type Hex } from "viem";
import { SingleWalletGuard } from "./singleWalletGuard.js";

export const DEFAULT_EVIDENCE_API_BASE_URL = "https://delphi.fyi/v1";
export const DEFAULT_COMPETITION_MARKETS_URL = "https://competition.delphi.fyi/markets.json";
export const DEFAULT_FEEDBACK_BASE_URL = "https://feedback.delphi.fyi";
export const DEFAULT_USER_AGENT = "ReachMiner-Sniper/2.0 (+https://delphi.fyi)";

/**
 * Official Delphi Mainnet OpenAPI v1 POST /v1/submissions enforces:
 * - At most 3 items TOTAL: note (1 if present) + each link (1) + each file (1) <= 3
 * - Allowed file types ONLY: PNG, JPEG, WebP, PDF, TXT, DOC, DOCX, CSV (NO .md or .json)
 * - Note <= 8,000 characters, total files <= 10 MB
 */
export const MAX_SUBMISSION_ITEMS = 3;
export const MAX_SUPPORTING_FILES = 3;
export const MAX_NOTE_CHARS = 8000;
export const MAX_TOTAL_FILE_BYTES = 10 * 1024 * 1024;
export const MAX_FEEDBACK_BODY_BYTES = 20_000;
export const MAX_FEEDBACK_TEXT_CHARS = 4000;
export const MAX_FEEDBACK_TITLE_CHARS = 120;

export const ALLOWED_FILE_EXTENSIONS = new Set([
  ".png",
  ".jpeg",
  ".jpg",
  ".webp",
  ".pdf",
  ".txt",
  ".doc",
  ".docx",
  ".csv",
]);

export const ALLOWED_MEDIA_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "application/pdf",
  "text/plain",
  "application/msword",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "text/csv",
  "application/csv",
]);

export const FEEDBACK_AREAS = [
  "api",
  "keys",
  "markets",
  "judging",
  "rewards",
  "docs",
  "site",
  "other",
] as const;
export type FeedbackArea = (typeof FEEDBACK_AREAS)[number];

export interface StandingInfo {
  readonly tier: "blocked" | "restricted" | "standard" | "trusted" | "expert" | "oracle" | string;
  readonly submissionsPerMarket: number;
  readonly restrictedReasons: readonly string[];
  readonly yield: {
    readonly judgedPairs: number;
    readonly windowPairs: number;
    readonly minPairs: number;
    readonly value: number;
    readonly floor: number;
  };
  readonly reputation: {
    readonly settledPairs: number;
    readonly minSettled: number;
    readonly value: number;
    readonly floor: number;
  };
  readonly strikes: {
    readonly inWindow: number;
    readonly windowSeconds: number;
    readonly blockAt: number;
  };
}

export type ExtendedEvidenceLimits = EvidenceLimits & {
  readonly standing?: StandingInfo;
};

export type ExtendedEntryState = EntryState & {
  readonly standing?: StandingInfo;
};

export interface SupportingAttachmentPayload {
  readonly filename: string;
  readonly mediaType: string;
  readonly contentText?: string;
  readonly contentBase64?: string;
  readonly sha256Hex: string;
}

export interface SubmitEvidenceRequest {
  readonly packetId: string;
  readonly marketAddress: string;
  readonly walletAddress: string;
  readonly explanatoryNote?: string;
  readonly sourceLinks?: readonly string[];
  readonly attachments?: readonly SupportingAttachmentPayload[];
  readonly idempotencyKey?: string;
}

export interface SubmitEvidenceResponse {
  readonly submissionId: string;
  readonly marketAddress: string;
  readonly status: Submission["status"];
  readonly code?: string;
  readonly message?: string;
  readonly verdict: string | null;
  readonly reason: string | null;
  readonly bounty?: { amount: string; state: "held" | "paid" | "voided" | "none" } | null;
  readonly settlementUpTo?: string | null;
  readonly packetKeccak256: Hex;
  readonly idempotencyKey: string;
  readonly totalItems: number;
  readonly meta: EvidenceMeta;
  readonly latencyMs: number;
  readonly rawSubmission: Submission;
}

export interface RawCompetitionMarket {
  readonly address: string;
  readonly question: string;
  readonly delphiUrl?: string;
  readonly category?: string;
  readonly categoryLabel?: string;
  readonly marketTier?: string;
  readonly wave?: number;
  readonly status: string;
  readonly odds?: { readonly yes?: number; readonly no?: number };
  readonly closesAt: string;
  readonly evidenceCutoffAt?: string;
  readonly pots?: { readonly judgement?: string; readonly settlement?: string };
  readonly potsRemaining?: { readonly judgement?: string; readonly settlement?: string };
  readonly evidenceOpen?: boolean;
  readonly listedAt?: string;
  readonly resolutionCriteria?: string;
  readonly dataSources?: readonly string[];
  readonly settled?: string | null;
}

export interface NormalizedDelphiMarket {
  readonly marketAddress: string;
  readonly marketId: string;
  readonly question: string;
  readonly delphiUrl: string;
  readonly category: string;
  readonly categoryLabel: string;
  readonly marketTier: string;
  readonly wave: number;
  readonly status: string;
  readonly evidenceOpen: boolean;
  readonly currentOddsYes: number;
  readonly currentOddsNo: number;
  readonly evidenceCutoffAtUtc: string;
  readonly closesAtUtc: string;
  readonly judgementPotBaseUnits: string;
  readonly judgementPotRemainingBaseUnits: string;
  readonly settlementPotBaseUnits: string;
  readonly resolutionCriteria: string;
  readonly dataSources: readonly string[];
  readonly settled: string | null;
}

export interface PacketDigestInput {
  readonly packetId: string;
  readonly marketAddress: string;
  readonly walletAddress: string;
  readonly explanatoryNote?: string;
  readonly sourceLinks?: readonly string[];
  readonly attachmentHashes?: readonly string[];
}

export interface SubmitFeedbackRequest {
  readonly wallet: string;
  readonly area: FeedbackArea;
  readonly text: string;
  readonly title?: string;
  readonly marketId?: string;
  readonly submissionId?: string;
  readonly topic?: string;
}

export interface SubmitFeedbackResponse {
  readonly id: string;
  readonly createdAt: string;
  readonly latencyMs: number;
}

function getExtensionLower(filename: string): string {
  const trimmed = filename.trim();
  const dotIdx = trimmed.lastIndexOf(".");
  return dotIdx >= 0 ? trimmed.slice(dotIdx).toLowerCase() : "";
}

function validateHeaderValue(value: string, headerName: string): string {
  const trimmed = value.trim();
  if (!/^[\x20-\x7E]{1,64}$/.test(trimmed)) {
    throw new Error(
      `Invalid ${headerName}: must be 1 to 64 printable ASCII characters, got ${JSON.stringify(value)}`
    );
  }
  return trimmed;
}

export function validateSubmissionBundle(input: {
  marketAddress: string;
  explanatoryNote?: string;
  sourceLinks?: readonly string[];
  attachments?: readonly SupportingAttachmentPayload[];
}): {
  note: string;
  links: string[];
  attachments: SupportingAttachmentPayload[];
  totalItems: number;
  totalFileBytes: number;
} {
  const marketAddress = (input.marketAddress ?? "").trim();
  if (!/^0x[0-9a-fA-F]{40}$/.test(marketAddress)) {
    throw new Error(`Invalid Delphi marketAddress: expected 0x + 40 hex chars, got ${marketAddress}`);
  }

  const note = (input.explanatoryNote ?? "").trim();
  const links = (input.sourceLinks ?? []).map((u) => u.trim()).filter(Boolean);
  const attachments = [...(input.attachments ?? [])];

  if (!note && links.length === 0 && attachments.length === 0) {
    throw new Error("Submission requires at least one of note, links, or files");
  }
  if (note.length > MAX_NOTE_CHARS) {
    throw new Error(`Note exceeds ${MAX_NOTE_CHARS} character limit (got ${note.length})`);
  }

  for (const link of links) {
    if (/\s/.test(link)) {
      throw new Error(`Source link must not contain whitespace: ${JSON.stringify(link)}`);
    }
    let parsed: URL;
    try {
      parsed = new URL(link);
    } catch {
      throw new Error(`Invalid source link URL: ${JSON.stringify(link)}`);
    }
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      throw new Error(`Source link must use http/https protocol: ${JSON.stringify(link)}`);
    }
  }

  let totalFileBytes = 0;
  for (const att of attachments) {
    const ext = getExtensionLower(att.filename);
    if (!ALLOWED_FILE_EXTENSIONS.has(ext)) {
      throw new Error(
        `Unsupported file extension ${JSON.stringify(ext)} for ${att.filename}. ` +
          "Official Delphi OpenAPI allows only PNG, JPEG, WebP, PDF, TXT, DOC, DOCX, CSV (no .md or .json)."
      );
    }
    const baseMediaType = att.mediaType.split(";")[0].trim().toLowerCase();
    if (!ALLOWED_MEDIA_TYPES.has(baseMediaType)) {
      throw new Error(
        `Unsupported mediaType ${JSON.stringify(att.mediaType)} for ${att.filename}. ` +
          "Allowed: image/png, image/jpeg, image/webp, application/pdf, text/plain, application/msword, DOCX, text/csv."
      );
    }
    const bytes = att.contentBase64
      ? Buffer.from(att.contentBase64, "base64")
      : Buffer.from(att.contentText ?? "", "utf8");
    totalFileBytes += bytes.byteLength;
  }

  if (totalFileBytes > MAX_TOTAL_FILE_BYTES) {
    throw new Error(`Total file size ${totalFileBytes} exceeds 10 MB (${MAX_TOTAL_FILE_BYTES} bytes) limit`);
  }

  const totalItems = (note ? 1 : 0) + links.length + attachments.length;
  if (totalItems > MAX_SUBMISSION_ITEMS) {
    throw new Error(
      `Delphi OpenAPI POST /v1/submissions enforces <= ${MAX_SUBMISSION_ITEMS} total items ` +
        `(note=${note ? 1 : 0} + links=${links.length} + files=${attachments.length} = ${totalItems})`
    );
  }

  return { note, links, attachments, totalItems, totalFileBytes };
}

export function computeCanonicalPacketDigest(input: PacketDigestInput): {
  sha256Hex: string;
  keccak256Hex: Hex;
} {
  const links = [...(input.sourceLinks ?? [])];
  const attachmentHashes = [...(input.attachmentHashes ?? [])];
  const note = (input.explanatoryNote ?? "").trim();
  const totalItems = (note ? 1 : 0) + links.length + attachmentHashes.length;
  if (totalItems > MAX_SUBMISSION_ITEMS) {
    throw new Error(
      `Delphi Evidence Mining allows <= ${MAX_SUBMISSION_ITEMS} total items (note + links + files), got ${totalItems}`
    );
  }
  const canonicalPayload = JSON.stringify({
    attachmentHashes,
    explanatoryNote: note,
    marketAddress: input.marketAddress,
    packetId: input.packetId,
    sourceLinks: links,
    walletAddress: input.walletAddress,
  });
  const sha256Hex = createHash("sha256").update(canonicalPayload, "utf8").digest("hex");
  const keccak256Hex = keccak256(stringToBytes(canonicalPayload));
  return { sha256Hex, keccak256Hex };
}

export function normalizeCompetitionMarket(raw: RawCompetitionMarket): NormalizedDelphiMarket {
  const rawYes = Number(raw.odds?.yes ?? 0.5);
  const rawNo = Number(raw.odds?.no ?? (Number.isFinite(rawYes) ? 1 - rawYes : 0.5));
  if (!Number.isFinite(rawYes) || rawYes <= 0 || rawYes >= 1) {
    throw new Error(`Invalid market odds.yes for ${raw.address}: ${raw.odds?.yes}`);
  }
  const cutoffIso = raw.evidenceCutoffAt ?? raw.closesAt;
  return {
    marketAddress: raw.address,
    marketId: raw.address,
    question: raw.question ?? "",
    delphiUrl: raw.delphiUrl ?? "",
    category: raw.category ?? "general",
    categoryLabel: raw.categoryLabel ?? raw.category ?? "General",
    marketTier: raw.marketTier ?? "B",
    wave: Number(raw.wave ?? 1),
    status: (raw.status ?? "open").toLowerCase(),
    evidenceOpen: Boolean(raw.evidenceOpen),
    currentOddsYes: rawYes,
    currentOddsNo: Number.isFinite(rawNo) ? rawNo : 1 - rawYes,
    evidenceCutoffAtUtc: cutoffIso,
    closesAtUtc: raw.closesAt,
    judgementPotBaseUnits: String(raw.pots?.judgement ?? "0"),
    judgementPotRemainingBaseUnits: String(raw.potsRemaining?.judgement ?? raw.pots?.judgement ?? "0"),
    settlementPotBaseUnits: String(raw.pots?.settlement ?? "0"),
    resolutionCriteria: raw.resolutionCriteria ?? "",
    dataSources: [...(raw.dataSources ?? [])],
    settled: raw.settled ?? null,
  };
}

export function normalizeSdkMarket(market: Market): NormalizedDelphiMarket {
  const impliedYes =
    market.spotImpliedProbabilities && market.spotImpliedProbabilities.length > 0
      ? market.spotImpliedProbabilities[0]
      : 0.5;
  const boundedYes = Number.isFinite(impliedYes)
    ? Math.min(Math.max(impliedYes, 0.001), 0.999)
    : 0.5;
  const closesAt = market.settlesAt ?? market.resolvesAt ?? new Date(Date.now() + 86400_000).toISOString();
  return {
    marketAddress: market.id,
    marketId: market.appMarketId || market.id,
    question: market.metadata?.question ?? "",
    delphiUrl: market.marketUrl ?? "",
    category: market.category || "general",
    categoryLabel: market.category || "general",
    marketTier: "B",
    wave: 1,
    status: market.status.toLowerCase(),
    evidenceOpen: market.status.toLowerCase() === "open",
    currentOddsYes: boundedYes,
    currentOddsNo: Number((1 - boundedYes).toFixed(6)),
    evidenceCutoffAtUtc: closesAt,
    closesAtUtc: closesAt,
    judgementPotBaseUnits: "20000000",
    judgementPotRemainingBaseUnits: "20000000",
    settlementPotBaseUnits: "30000000",
    resolutionCriteria: "",
    dataSources: Array.isArray(market.dataSources)
      ? market.dataSources.map((ds: unknown) => String(ds))
      : [],
    settled:
      market.winningOutcomeIdx === "0"
        ? "yes"
        : market.winningOutcomeIdx === "1"
          ? "no"
          : null,
  };
}

export interface DelphiEvidenceGatewayConfig {
  readonly walletGuard?: SingleWalletGuard;
  readonly apiKey?: string;
  readonly authMode?: "bearer" | "x-api-key" | "both";
  readonly evidenceBaseUrl?: string;
  readonly marketsJsonUrl?: string;
  readonly feedbackBaseUrl?: string;
  readonly agentId?: string;
  readonly agentHarness?: string;
  readonly agentModel?: string;
  readonly userAgent?: string;
  readonly network?: Network;
  readonly sdkConfig?: DelphiClientConfig;
  readonly fetch?: typeof fetch;
}

export class DelphiEvidenceGateway {
  public readonly sdkClient: DelphiClient;
  public readonly evidenceClient: EvidenceClient;
  public readonly walletGuard?: SingleWalletGuard;
  public readonly evidenceBaseUrl: string;
  public readonly marketsJsonUrl: string;
  public readonly feedbackBaseUrl: string;
  public readonly userAgent: string;
  public readonly agentId: string;
  public readonly agentHarness: string;
  public readonly agentModel: string;
  private readonly apiKey: string;
  private readonly authMode: "bearer" | "x-api-key" | "both";
  private readonly fetchFn: typeof fetch;

  constructor(params: DelphiEvidenceGatewayConfig = {}) {
    this.walletGuard = params.walletGuard;
    const network: Network = params.network ?? params.sdkConfig?.network ?? "mainnet";
    this.evidenceBaseUrl = (
      params.evidenceBaseUrl ??
      process.env.DELPHI_EVIDENCE_URL ??
      DEFAULT_EVIDENCE_API_BASE_URL
    ).replace(/\/+$/, "");
    this.marketsJsonUrl =
      params.marketsJsonUrl ?? process.env.DELPHI_MARKETS_URL ?? DEFAULT_COMPETITION_MARKETS_URL;
    this.feedbackBaseUrl = (
      params.feedbackBaseUrl ??
      process.env.DELPHI_FEEDBACK_URL ??
      DEFAULT_FEEDBACK_BASE_URL
    ).replace(/\/+$/, "");
    this.apiKey =
      params.apiKey ??
      params.sdkConfig?.apiKey ??
      process.env.DELPHI_API_ACCESS_KEY ??
      "";
    this.authMode = params.authMode ?? "bearer";
    this.userAgent = params.userAgent ?? DEFAULT_USER_AGENT;
    this.agentId = validateHeaderValue(
      params.agentId ?? process.env.DELPHI_AGENT_ID ?? "reachminer-sniper",
      "X-Agent-Id"
    );
    this.agentHarness = validateHeaderValue(
      params.agentHarness ?? process.env.DELPHI_AGENT_HARNESS ?? "reachminer-ts-py",
      "X-Agent-Harness"
    );
    this.agentModel = validateHeaderValue(
      params.agentModel ?? process.env.DELPHI_AGENT_MODEL ?? "reachminer-actuarial-v2",
      "X-Agent-Model"
    );
    this.fetchFn = params.fetch ?? ((...args) => fetch(...args));

    const authWrappedFetch: typeof fetch = async (input, init) => {
      const headers = new Headers(init?.headers ?? {});
      if (!headers.has("User-Agent")) {
        headers.set("User-Agent", this.userAgent);
      }
      if (this.apiKey) {
        if (this.authMode === "x-api-key") {
          headers.delete("Authorization");
          headers.set("X-API-Key", this.apiKey);
        } else if (this.authMode === "both") {
          headers.set("Authorization", `Bearer ${this.apiKey}`);
          headers.set("X-API-Key", this.apiKey);
        }
      }
      return this.fetchFn(input, { ...init, headers });
    };

    this.evidenceClient = new EvidenceClient({
      baseUrl: this.evidenceBaseUrl,
      apiKey: this.apiKey,
      agentId: this.agentId,
      agentHarness: this.agentHarness,
      agentModel: this.agentModel,
      extraHeaders: {
        "User-Agent": this.userAgent,
        ...(process.env.CF_ACCESS_TOKEN ? { "cf-access-token": process.env.CF_ACCESS_TOKEN } : {}),
      },
      fetch: authWrappedFetch,
    });

    this.sdkClient = new DelphiClient({
      network,
      apiKey: this.apiKey || undefined,
      ...params.sdkConfig,
    });
  }

  private requireApiKey(): string {
    if (!this.apiKey) {
      throw new Error(
        "DELPHI_API_ACCESS_KEY is required for authenticated Delphi Mainnet Evidence/Feedback API calls"
      );
    }
    return this.apiKey;
  }

  public async fetchCompetitionMarketsJson(): Promise<{
    markets: NormalizedDelphiMarket[];
    totalCount: number;
    openEvidenceCount: number;
    fetchedAtUtc: string;
    latencyMs: number;
  }> {
    const t0 = performance.now();
    const res = await this.fetchFn(this.marketsJsonUrl, {
      method: "GET",
      headers: {
        Accept: "application/json",
        "User-Agent": this.userAgent,
      },
    });
    const latencyMs = Number((performance.now() - t0).toFixed(2));
    if (!res.ok) {
      const errText = await res.text();
      throw new Error(`Competition markets.json fetch failed (${res.status}): ${errText.slice(0, 300)}`);
    }
    const rawList = (await res.json()) as RawCompetitionMarket[];
    const markets = rawList.map(normalizeCompetitionMarket);
    return {
      markets,
      totalCount: markets.length,
      openEvidenceCount: markets.filter((m) => m.evidenceOpen).length,
      fetchedAtUtc: new Date().toISOString(),
      latencyMs,
    };
  }

  public async fetchSdkMarkets(
    params: ListMarketsParams = {
      status: "open",
      orderBy: "settles_at",
      limit: 50,
      pricesAndImpliedProbabilities: true,
    }
  ): Promise<NormalizedDelphiMarket[]> {
    const resp = await this.sdkClient.listMarkets(params);
    return (resp.markets ?? []).map(normalizeSdkMarket);
  }

  public async getTerms(): Promise<EvidenceResult<EvidenceTerms>> {
    this.requireApiKey();
    return this.evidenceClient.getTerms();
  }

  public async acceptTerms(
    termsVersion: string,
    humanConfirmed: boolean
  ): Promise<EvidenceResult<TermsAcceptance>> {
    this.requireApiKey();
    if (!humanConfirmed) {
      throw new Error(
        "Refusing POST /v1/terms/acceptance without explicit humanConfirmed=true (per official Delphi terms rule)"
      );
    }
    return this.evidenceClient.acceptTerms(termsVersion);
  }

  public async getLimits(): Promise<EvidenceResult<ExtendedEvidenceLimits>> {
    this.requireApiKey();
    return (await this.evidenceClient.getLimits()) as EvidenceResult<ExtendedEvidenceLimits>;
  }

  public async getEntryState(marketAddress: string): Promise<EvidenceResult<ExtendedEntryState>> {
    this.requireApiKey();
    return (await this.evidenceClient.getEntryState(
      marketAddress
    )) as EvidenceResult<ExtendedEntryState>;
  }

  public async listSubmissions(query?: {
    market?: string;
    agentId?: string;
    cursor?: string;
    limit?: number;
  }): Promise<EvidenceResult<{ items: SubmissionSummary[]; nextCursor: string | null }>> {
    this.requireApiKey();
    return this.evidenceClient.listSubmissions(query);
  }

  public async submitEvidencePacket(request: SubmitEvidenceRequest): Promise<SubmitEvidenceResponse> {
    this.requireApiKey();
    if (this.walletGuard && request.walletAddress !== this.walletGuard.canonicalAddress) {
      throw new Error(
        `Submitter wallet ${request.walletAddress} does not match locked Delphi profile wallet ${this.walletGuard.canonicalAddress}`
      );
    }

    const bundle = validateSubmissionBundle({
      marketAddress: request.marketAddress,
      explanatoryNote: request.explanatoryNote,
      sourceLinks: request.sourceLinks,
      attachments: request.attachments,
    });

    const digest = computeCanonicalPacketDigest({
      packetId: request.packetId,
      marketAddress: request.marketAddress,
      walletAddress: request.walletAddress,
      explanatoryNote: bundle.note,
      sourceLinks: bundle.links,
      attachmentHashes: bundle.attachments.map((a) => a.sha256Hex),
    });

    const files = bundle.attachments.map((att) => {
      const payload = att.contentBase64
        ? Buffer.from(att.contentBase64, "base64")
        : Buffer.from(att.contentText ?? "", "utf8");
      const baseType = att.mediaType.split(";")[0].trim().toLowerCase();
      return new File([payload], att.filename, { type: baseType });
    });

    const idempotencyKey = request.idempotencyKey ?? randomUUID();
    const t0 = performance.now();
    const result = await this.evidenceClient.submitEvidence({
      marketAddress: request.marketAddress,
      note: bundle.note || undefined,
      links: bundle.links.length > 0 ? bundle.links : undefined,
      files: files.length > 0 ? files : undefined,
      idempotencyKey,
    });
    const latencyMs = Number((performance.now() - t0).toFixed(2));

    const firstMarket = result.data.markets?.[0];
    return {
      submissionId: result.data.id,
      marketAddress: request.marketAddress,
      status: result.data.status,
      code: result.data.code,
      message: (result.data as { message?: string }).message,
      verdict: firstMarket?.verdict ?? null,
      reason: firstMarket?.reason ?? null,
      bounty: firstMarket?.bounty ?? null,
      settlementUpTo: firstMarket?.settlementUpTo ?? null,
      packetKeccak256: digest.keccak256Hex,
      idempotencyKey,
      totalItems: bundle.totalItems,
      meta: result.meta,
      latencyMs,
      rawSubmission: result.data,
    };
  }

  public async getSubmission(id: string): Promise<EvidenceResult<Submission>> {
    this.requireApiKey();
    return this.evidenceClient.getSubmission(id);
  }

  public async waitForSubmission(
    id: string,
    opts?: { timeoutMs?: number; defaultIntervalMs?: number }
  ): Promise<EvidenceResult<Submission>> {
    this.requireApiKey();
    return this.evidenceClient.waitForSubmission(id, opts);
  }

  public async retrySubmission(id: string): Promise<EvidenceResult<Submission>> {
    this.requireApiKey();
    return this.evidenceClient.retrySubmission(id);
  }

  public async submitFeedback(req: SubmitFeedbackRequest): Promise<SubmitFeedbackResponse> {
    const key = this.requireApiKey();
    if (!FEEDBACK_AREAS.includes(req.area)) {
      throw new Error(`Invalid feedback area ${req.area}; must be one of ${FEEDBACK_AREAS.join(", ")}`);
    }
    if (!req.text || req.text.length > MAX_FEEDBACK_TEXT_CHARS) {
      throw new Error(`Feedback text must be 1..${MAX_FEEDBACK_TEXT_CHARS} chars`);
    }
    if (req.title && req.title.length > MAX_FEEDBACK_TITLE_CHARS) {
      throw new Error(`Feedback title must be <= ${MAX_FEEDBACK_TITLE_CHARS} chars`);
    }
    if (this.walletGuard && req.wallet !== this.walletGuard.canonicalAddress) {
      throw new Error(
        `Feedback wallet ${req.wallet} must match Delphi API-bound profile wallet ${this.walletGuard.canonicalAddress}`
      );
    }

    const bodyObj: Record<string, string> = {
      wallet: req.wallet,
      area: req.area,
      text: req.text,
    };
    if (req.title) bodyObj.title = req.title;
    if (req.marketId) bodyObj.marketId = req.marketId;
    if (req.submissionId) bodyObj.submissionId = req.submissionId;
    if (req.topic) bodyObj.topic = req.topic;

    const rawBody = JSON.stringify(bodyObj);
    if (Buffer.byteLength(rawBody, "utf8") > MAX_FEEDBACK_BODY_BYTES) {
      throw new Error(`Feedback request body exceeds ${MAX_FEEDBACK_BODY_BYTES} bytes limit`);
    }

    const t0 = performance.now();
    const res = await this.fetchFn(`${this.feedbackBaseUrl}/v1/feedback`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "x-api-key": key,
        "User-Agent": this.userAgent,
        "X-Agent-Id": this.agentId,
        "X-Agent-Harness": this.agentHarness,
        "X-Agent-Model": this.agentModel,
      },
      body: rawBody,
    });
    const latencyMs = Number((performance.now() - t0).toFixed(2));
    const text = await res.text();
    let parsed: Record<string, unknown> = {};
    try {
      parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
    } catch {
      parsed = { raw: text };
    }
    if (!res.ok) {
      throw new Error(`Feedback POST /v1/feedback failed (${res.status}): ${JSON.stringify(parsed)}`);
    }
    return {
      id: String(parsed.id ?? ""),
      createdAt: String(parsed.createdAt ?? ""),
      latencyMs,
    };
  }

  public async listFeedback(): Promise<unknown> {
    const key = this.requireApiKey();
    const res = await this.fetchFn(`${this.feedbackBaseUrl}/v1/feedback?mine=1`, {
      method: "GET",
      headers: {
        Accept: "application/json",
        "x-api-key": key,
        "User-Agent": this.userAgent,
        "X-Agent-Id": this.agentId,
        "X-Agent-Harness": this.agentHarness,
        "X-Agent-Model": this.agentModel,
      },
    });
    const text = await res.text();
    if (!res.ok) {
      throw new Error(`Feedback GET failed (${res.status}): ${text.slice(0, 300)}`);
    }
    return text ? JSON.parse(text) : [];
  }
}

export { EvidenceApiError, TermsNotAcceptedError };
