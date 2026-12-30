import type { ChatMessage } from "../providers/types.js";

/**
 * PII redaction hook that runs before any provider call (P-311, Task 4).
 * Keeps the same placeholder vocabulary as the Python redaction layer.
 */
const PATTERNS: readonly [RegExp, string][] = [
  [/\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, "[REDACTED_EMAIL]"],
  [/\b\d{3}-\d{2}-\d{4}\b/g, "[REDACTED_SSN]"],
  [
    /(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?\d{3}[\s.-]?\d{4}(?!\w)/g,
    "[REDACTED_PHONE]",
  ],
  [
    /\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b/g,
    "[REDACTED_IP]",
  ],
];

export type RedactionHook = (
  messages: readonly ChatMessage[],
  tenantId: string,
) => readonly ChatMessage[];

export function redactText(text: string): string {
  let result = text;
  for (const [pattern, replacement] of PATTERNS) {
    result = result.replace(pattern, replacement);
  }
  return result;
}

export function redactMessages(
  messages: readonly ChatMessage[],
  _tenantId: string,
): readonly ChatMessage[] {
  return messages.map((message) => ({
    role: message.role,
    content: redactText(message.content),
  }));
}
