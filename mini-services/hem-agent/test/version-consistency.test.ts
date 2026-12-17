// Version consistency (beta.8 release task): the agent binary reports
// AGENT_VERSION, the Windows Setup is named from hem-agent/package.json, and
// the CLI reports hem/__init__.py — all must carry the SAME version so no
// contradictory version ships inside a release package by accident.
import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { AGENT_VERSION } from "../src/config";

const ROOT = join(import.meta.dir, "..", "..", ".."); // test/ → hem-agent/ → mini-services/ → repo root

test("AGENT_VERSION matches hem-agent package.json", () => {
  const pkg = JSON.parse(
    readFileSync(join(import.meta.dir, "..", "package.json"), "utf-8"),
  ) as { version: string };
  expect(AGENT_VERSION).toBe(pkg.version);
});

test("AGENT_VERSION matches root package.json (panel)", () => {
  const pkg = JSON.parse(readFileSync(join(ROOT, "package.json"), "utf-8")) as { version: string };
  expect(AGENT_VERSION).toBe(pkg.version);
});

test("AGENT_VERSION matches the CLI (hem/__init__.py)", () => {
  const initPy = readFileSync(
    join(ROOT, "headscale-easy-manager", "src", "hem", "__init__.py"),
    "utf-8",
  );
  const m = /__version__ = "([^"]+)"/.exec(initPy);
  expect(m?.[1]).toBe(AGENT_VERSION);
});
