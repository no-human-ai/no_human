// Which lines of a unified diff are file headers, and which are changes.
//
// `line.startsWith("---")` alone cannot tell. A DELETED line whose own content
// begins with `--` (a SQL or Lua comment, a CLI flag) renders as `--- ...`, and
// an ADDED line beginning with `++` (`++i;`) renders as `+++...`. Both look like
// headers at column 0. The real `---`/`+++` pair only ever appears between
// `diff --git` and that file's first `@@`, so position decides, not spelling.
// Same rule as `parse_changed_lines` in src/no_human/review/lint_evidence.py.

/** One CSS class per input line: diff-file, diff-hunk, diff-meta, diff-add, diff-del or diff-ctx. */
export function classifyDiffLines(lines) {
  let inHeader = true;
  return lines.map((line) => {
    if (line.startsWith("diff --git")) {
      inHeader = true;
      return "diff-meta";
    }
    if (line.startsWith("@@")) {
      inHeader = false;
      return "diff-hunk";
    }
    if (inHeader && (line.startsWith("+++") || line.startsWith("---"))) return "diff-file";
    if (line.startsWith("diff ") || line.startsWith("index ")) return "diff-meta";
    if (line.startsWith("+")) return "diff-add";
    if (line.startsWith("-")) return "diff-del";
    return "diff-ctx";
  });
}
