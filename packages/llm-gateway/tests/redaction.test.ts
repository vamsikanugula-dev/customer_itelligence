import assert from "node:assert/strict";
import { test } from "node:test";

import { redactMessages, redactText } from "../src/redaction/hook.js";

test("redaction hook masks PII before provider calls", () => {
  const text = "Email jane@acme.com, call 555-123-4567, SSN 123-45-6789, IP 10.0.0.1";
  const redacted = redactText(text);
  assert.equal(
    redacted,
    "Email [REDACTED_EMAIL], call [REDACTED_PHONE], SSN [REDACTED_SSN], IP [REDACTED_IP]",
  );
  assert.deepEqual(
    redactMessages([{ role: "user", content: text }], "tenant-1"),
    [
      {
        role: "user",
        content:
          "Email [REDACTED_EMAIL], call [REDACTED_PHONE], SSN [REDACTED_SSN], IP [REDACTED_IP]",
      },
    ],
  );
});
