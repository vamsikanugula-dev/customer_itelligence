import {Ajv2020} from "ajv/dist/2020.js";
import type { AnySchema } from "ajv";
import { readFileSync } from "node:fs";
import path from "node:path";

const ajv = new Ajv2020({ allErrors: true });

const schemaDirectory = path.resolve(
  process.cwd(),
  "../../packages/schemas/workflow-contracts",
);

function loadSchema(filename: string): AnySchema {
  const schemaPath = path.join(schemaDirectory, filename);
  return JSON.parse(readFileSync(schemaPath, "utf-8")) as AnySchema;
}

const validators = {
  loaded: ajv.compile(loadSchema("loaded-raw-item.schema.json")),
  understood: ajv.compile(loadSchema("understood-raw-item.schema.json")),
  resolved: ajv.compile(loadSchema("resolved-raw-item.schema.json")),
};

export function validatePayload(
  payload: unknown,
  contract: keyof typeof validators,
): void {
  const validator = validators[contract];

  if (!validator(payload)) {
    throw new Error(
      `Invalid ${contract} payload: ${ajv.errorsText(validator.errors)}`,
    );
  }
}
