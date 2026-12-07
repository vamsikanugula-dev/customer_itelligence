import assert from "node:assert/strict";
import { test } from "node:test";
import { SignJWT } from "jose";

import {
  AuthenticationError,
  verifyAccessToken,
  type JwtAuthConfig,
} from "../src/auth/jwt.js";

const SECRET = "test-only-secret-that-is-at-least-32-bytes";
const TENANT_ID = "123e4567-e89b-42d3-a456-426614174000";

const config: JwtAuthConfig = {
  secret: SECRET,
  issuer: "customer-intelligence-test",
  audience: "llm-gateway-test",
};

async function createToken(options: {
  secret?: string;
  issuer?: string;
  audience?: string;
  tenantId?: string;
  subject?: string;
  expiresIn?: number;
  algorithm?: "HS256" | "HS512";
} = {}): Promise<string> {
  const now = Math.floor(Date.now() / 1000);

  return new SignJWT({
    tenant_id: options.tenantId ?? TENANT_ID,
  })
    .setProtectedHeader({ alg: options.algorithm ?? "HS256" })
    .setIssuer(options.issuer ?? config.issuer)
    .setAudience(options.audience ?? config.audience)
    .setSubject(options.subject ?? "temporal-worker")
    .setIssuedAt(now)
    .setExpirationTime(now + (options.expiresIn ?? 60))
    .sign(new TextEncoder().encode(options.secret ?? SECRET));
}

test("accepts a valid token and extracts trusted tenant identity", async () => {
  const token = await createToken();
  const principal = await verifyAccessToken(token, config);

  assert.equal(principal.subject, "temporal-worker");
  assert.equal(principal.tenantId, TENANT_ID);
  assert.equal(typeof principal.issuedAt, "number");
  assert.equal(typeof principal.expiresAt, "number");
  assert.equal(Object.isFrozen(principal), true);
});

test("rejects a token with an invalid signature", async () => {
  const token = await createToken();

  await assert.rejects(
    verifyAccessToken(token, {
      ...config,
      secret: "different-test-secret-that-is-32-bytes",
    }),
    AuthenticationError,
  );
});

test("rejects expired tokens", async () => {
  const token = await createToken({ expiresIn: -10 });

  await assert.rejects(
    verifyAccessToken(token, config),
    AuthenticationError,
  );
});

test("rejects tokens with the wrong issuer", async () => {
  const token = await createToken({ issuer: "untrusted-issuer" });

  await assert.rejects(
    verifyAccessToken(token, config),
    AuthenticationError,
  );
});

test("rejects tokens with the wrong audience", async () => {
  const token = await createToken({ audience: "another-service" });

  await assert.rejects(
    verifyAccessToken(token, config),
    AuthenticationError,
  );
});

test("rejects tokens signed with an unsupported algorithm", async () => {
  const token = await createToken({ algorithm: "HS512" });

  await assert.rejects(
    verifyAccessToken(token, config),
    AuthenticationError,
  );
});

test("rejects tokens with an invalid tenant UUID", async () => {
  const token = await createToken({ tenantId: "not-a-uuid" });

  await assert.rejects(
    verifyAccessToken(token, config),
    AuthenticationError,
  );
});

test("rejects empty tokens", async () => {
  await assert.rejects(
    verifyAccessToken("", config),
    AuthenticationError,
  );
});

test("rejects a JWT secret shorter than 32 bytes", async () => {
  const token = await createToken();

  await assert.rejects(
    verifyAccessToken(token, {
      ...config,
      secret: "short",
    }),
    /JWT secret must contain at least 32 bytes/,
  );
});
