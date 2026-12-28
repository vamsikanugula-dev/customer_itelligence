
import dotenv from "dotenv";
import { SignJWT } from "jose";
import { resolve } from "node:path";

import { loadConfig } from "../src/config.js";

dotenv.config({
  path: resolve(process.cwd(), "../../.env"),
});

async function main(): Promise<void> {
  const config = loadConfig();
  const tenantId = process.env.TEST_TENANT_ID;

  if (!tenantId) {
    throw new Error("TEST_TENANT_ID is required.");
  }

  const token = await new SignJWT({
    tenant_id: tenantId,
  })
    .setProtectedHeader({ alg: "HS256" })
    .setSubject("identity-api-test")
    .setIssuer(config.jwtAuth.issuer)
    .setAudience(config.jwtAuth.audience)
    .setIssuedAt()
    .setExpirationTime("5m")
    .sign(new TextEncoder().encode(config.jwtAuth.secret));

  console.log(token);
}

main().catch((error: unknown) => {
  console.error(error);
  process.exit(1);
});
