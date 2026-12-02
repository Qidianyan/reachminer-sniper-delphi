import { getAddress, type Address } from "viem";

const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";

export class SybilWalletViolationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SybilWalletViolationError";
  }
}

export interface WalletIdentityLock {
  readonly canonicalAddress: Address;
  readonly delphiProfileWallet: Address;
  readonly apiBoundWallet: Address;
  readonly dorahacksWallet: Address;
  readonly externalWallet?: Address;
  readonly separateExternalSigner: boolean;
}

export function normalizeStrictEip55(rawAddress: string, label: string): Address {
  const trimmed = (rawAddress ?? "").trim();
  if (!/^0[xX][0-9a-fA-F]{40}$/.test(trimmed)) {
    throw new SybilWalletViolationError(`Invalid EVM hex address for ${label}: "${rawAddress}"`);
  }
  const normalizedPrefix = `0x${trimmed.slice(2)}`;
  const body = normalizedPrefix.slice(2);
  const hasMixedCase = body !== body.toLowerCase() && body !== body.toUpperCase();
  const checksummed = getAddress(`0x${body.toLowerCase()}`);
  if (hasMixedCase && normalizedPrefix !== checksummed) {
    throw new SybilWalletViolationError(
      `Strict EIP-55 checksum mismatch for ${label}: got ${trimmed}, expected ${checksummed}`
    );
  }
  if (checksummed === ZERO_ADDRESS) {
    throw new SybilWalletViolationError(`Zero address is forbidden for ${label}`);
  }
  return checksummed;
}

export class SingleWalletGuard {
  public readonly canonicalAddress: Address;
  public readonly delphiProfileWallet: Address;
  public readonly apiBoundWallet: Address;
  public readonly dorahacksWallet: Address;
  public readonly externalWallet?: Address;
  public readonly separateExternalSigner: boolean;

  private constructor(lock: WalletIdentityLock) {
    this.canonicalAddress = lock.canonicalAddress;
    this.delphiProfileWallet = lock.delphiProfileWallet;
    this.apiBoundWallet = lock.apiBoundWallet;
    this.dorahacksWallet = lock.dorahacksWallet;
    this.externalWallet = lock.externalWallet;
    this.separateExternalSigner = lock.separateExternalSigner;
  }

  /**
   * Enforce 100% identity across Delphi profile wallet (auto-created by delphi.fyi when signing in
   * with MetaMask/social or EOA), Delphi Mainnet API key wallet, and DoraHacks BUIDL wallet.
   * Any separate external MetaMask/EOA wallet is tracked distinctly via `externalWallet` so it is
   * never confused with the Delphi profile account wallet.
   */
  public static verifyAndLock(
    delphiProfileWallet: string,
    apiBoundWallet?: string,
    dorahacksWallet?: string,
    externalWallet?: string
  ): SingleWalletGuard {
    const addrProfile = normalizeStrictEip55(delphiProfileWallet, "delphiProfileWallet");
    const addrApi =
      apiBoundWallet && apiBoundWallet.trim()
        ? normalizeStrictEip55(apiBoundWallet, "apiBoundWallet")
        : addrProfile;
    const addrDora =
      dorahacksWallet && dorahacksWallet.trim()
        ? normalizeStrictEip55(dorahacksWallet, "dorahacksWallet")
        : addrProfile;

    if (addrProfile !== addrApi || addrProfile !== addrDora) {
      throw new SybilWalletViolationError(
        `Anti-Sybil hard lock violated: delphiProfile=${addrProfile}, api=${addrApi}, dorahacks=${addrDora}`
      );
    }

    const addrExternal =
      externalWallet && externalWallet.trim()
        ? normalizeStrictEip55(externalWallet, "externalWallet")
        : undefined;

    return new SingleWalletGuard({
      canonicalAddress: addrProfile,
      delphiProfileWallet: addrProfile,
      apiBoundWallet: addrApi,
      dorahacksWallet: addrDora,
      externalWallet: addrExternal,
      separateExternalSigner: Boolean(addrExternal && addrExternal !== addrProfile),
    });
  }

  public static fromEnv(env: NodeJS.ProcessEnv = process.env): SingleWalletGuard {
    const profileRaw = env.DELPHI_PROFILE_WALLET?.trim() ?? "";
    const walletRaw = env.DELPHI_WALLET_ADDRESS?.trim() ?? "";

    if (profileRaw && walletRaw) {
      const pNorm = normalizeStrictEip55(profileRaw, "DELPHI_PROFILE_WALLET");
      const wNorm = normalizeStrictEip55(walletRaw, "DELPHI_WALLET_ADDRESS");
      if (pNorm !== wNorm) {
        throw new SybilWalletViolationError(
          `DELPHI_PROFILE_WALLET (${pNorm}) conflicts with DELPHI_WALLET_ADDRESS (${wNorm}); ` +
            "use DELPHI_EXTERNAL_WALLET for a separate external MetaMask/EOA address."
        );
      }
    }

    const primaryProfile = profileRaw || walletRaw;
    if (!primaryProfile) {
      throw new SybilWalletViolationError(
        "Missing DELPHI_PROFILE_WALLET / DELPHI_WALLET_ADDRESS environment variable"
      );
    }

    return SingleWalletGuard.verifyAndLock(
      primaryProfile,
      env.DELPHI_API_BOUND_WALLET,
      env.DORAHACKS_BUIDL_WALLET,
      env.DELPHI_EXTERNAL_WALLET ?? env.EXTERNAL_WALLET_ADDRESS
    );
  }
}
