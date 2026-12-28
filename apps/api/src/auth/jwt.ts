
import { jwtVerify } from "jose";

export interface JwtAuthConfig {
  readonly secret: string;
  readonly issuer: string;
  readonly audience: string;
}

export interface AuthenticatedPrincipal {
  readonly subject: string;
  readonly tenantId: string;
  readonly issuedAt: number;
  readonly expiresAt: number;
}

export class AuthenticationError extends Error {
  constructor(message = "Invalid authentication credentials.") {
    super(message);
    this.name = "AuthenticationError";
  }
}

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function validateConfig(config: JwtAuthConfig): Uint8Array {
  if (new TextEncoder().encode(config.secret).length < 32) {
    throw new Error("JWT secret must contain at least 32 bytes.");
  }

  if (!config.issuer.trim() || !config.audience.trim()) {
    throw new Error("JWT issuer and audience must not be empty.");
  }

  return new TextEncoder().encode(config.secret);
}

export async function verifyAccessToken(
  token: string,
  config: JwtAuthConfig,
): Promise<AuthenticatedPrincipal> {
  const key = validateConfig(config);

  if (!token.trim()) {
    throw new AuthenticationError();
  }

  try {
    const { payload } = await jwtVerify(token, key, {
      algorithms: ["HS256"],
      issuer: config.issuer,
      audience: config.audience,
      requiredClaims: ["sub", "tenant_id", "iat", "exp"],
    });

    const tenantId = payload.tenant_id;

    if (
      typeof payload.sub !== "string" ||
      payload.sub.trim() === "" ||
      typeof tenantId !== "string" ||
      !UUID_PATTERN.test(tenantId) ||
      typeof payload.iat !== "number" ||
      typeof payload.exp !== "number"
    ) {
      throw new AuthenticationError();
    }

    return Object.freeze({
      subject: payload.sub,
      tenantId,
      issuedAt: payload.iat,
      expiresAt: payload.exp,
    });
  } catch {
    throw new AuthenticationError();
  }
}
