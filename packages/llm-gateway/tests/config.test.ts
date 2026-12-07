import assert from "node:assert/strict";
import { test } from "node:test";

import { loadConfig } from "../src/config.js";

test("uses default configuration", () => {
  const config = loadConfig({});

  assert.equal(config.host, "127.0.0.1");
  assert.equal(config.port, 4010);
  assert.equal(config.environment, "development");
});

test("loads supplied environment values", () => {
  const config = loadConfig({
    GATEWAY_HOST: "0.0.0.0",
    GATEWAY_PORT: "5000",
    NODE_ENV: "test",
  });

  assert.equal(config.host, "0.0.0.0");
  assert.equal(config.port, 5000);
  assert.equal(config.environment, "test");
});

test("rejects invalid ports", () => {
  for (const value of ["abc", "70000", "0", "-1", "1.5"]) {
    assert.throws(
      () => loadConfig({ GATEWAY_PORT: value }),
      /GATEWAY_PORT must be an integer/,
    );
  }
});

test("returns an immutable configuration", () => {
  const config = loadConfig({});

  assert.equal(Object.isFrozen(config), true);
});
