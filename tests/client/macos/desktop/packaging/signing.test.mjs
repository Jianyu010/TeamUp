import assert from "node:assert/strict";
import { basename } from "node:path";
import test from "node:test";
import { checkSigning } from "../../../../../client/macos/desktop/packaging/signing.mjs";

function signature(file, team = "TESTTEAM01") {
  return [
    "Authority=Developer ID Application: Test",
    "TeamIdentifier=" + team,
    "designated => identifier " + basename(file),
  ].join("\n");
}

test("distribution verifies both components across upgrades", async () => {
  const current = "new/TeamUp.app", prior = "old/TeamUp.app";
  await checkSigning(current, prior, signature);
  for (const inspect of [
    () => "designated => cdhash fixture",
    file => signature(file, file.startsWith("old") ? "TESTTEAM02" : "TESTTEAM01"),
    file => signature(file, file.endsWith("keychain") ? "TESTTEAM02" : "TESTTEAM01"),
    file => signature(file) + (file === current ? " changed" : ""),
    file => signature(file) + (file.startsWith("old") && file.endsWith("keychain") ? " changed" : ""),
  ]) await assert.rejects(checkSigning(current, prior, inspect));
});
