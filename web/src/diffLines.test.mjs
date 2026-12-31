import test from "node:test";
import assert from "node:assert/strict";
import { classifyDiffLines } from "./diffLines.js";
import { diffStats } from "./slideOverSummary.js";

// Real `git diff` output: two SQL comments deleted, one `++i;` added.
// `git diff --numstat` reports 1 added, 2 deleted for it.
const LOOKALIKES = [
  "diff --git a/m.sql b/m.sql",
  "index 8919ca8..6f43ebb 100644",
  "--- a/m.sql",
  "+++ b/m.sql",
  "@@ -1,4 +1,3 @@",
  "--- drop old index",
  "--- rebuild later",
  " SELECT 1;",
  " int i;",
  "+++i;",
];

test("a changed line that looks like a file header is still a change", () => {
  assert.deepEqual(classifyDiffLines(LOOKALIKES), [
    "diff-meta", "diff-meta", "diff-file", "diff-file", "diff-hunk",
    "diff-del", "diff-del", "diff-ctx", "diff-ctx", "diff-add",
  ]);
});

test("diffStats agrees with git numstat on lines that look like headers", () => {
  assert.deepEqual(diffStats(LOOKALIKES.join("\n")), { added: 1, removed: 2, files: 1 });
});

test("the next file's real headers are headers again after a hunk", () => {
  const two = [...LOOKALIKES, "diff --git a/b.js b/b.js", "--- a/b.js", "+++ b/b.js", "@@ -1 +1 @@", "-x", "+y"];
  assert.deepEqual(classifyDiffLines(two).slice(-6), [
    "diff-meta", "diff-file", "diff-file", "diff-hunk", "diff-del", "diff-add",
  ]);
  assert.deepEqual(diffStats(two.join("\n")), { added: 2, removed: 3, files: 2 });
});
