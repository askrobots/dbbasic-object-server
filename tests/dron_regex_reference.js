// The ECMAScript reading of the DRON regular-expression cases (docs/dron.md,
// "Regular expressions"). It reads {"patterns": [...], "refused": [...],
// "samples": [...]} on stdin and writes, for each pattern, the samples the
// WHOLE of which it matches under the `u` flag: `^(?:pattern)$`.
//
//   python tests/test_dron_regex.py | node tests/dron_regex_reference.js \
//       > tests/dron_regex_ecmascript.json
//
// tests/test_dron_regex.py compares the engine with the file this writes, and
// runs this script itself when `node` is installed.
"use strict";

let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", () => {
  const cases = JSON.parse(input);
  const compiles = (pattern, flags) => {
    try { new RegExp("^(?:" + pattern + ")$", flags); return true; } catch (error) { return false; }
  };
  const matches = {};
  for (const pattern of cases.patterns) {
    const whole = new RegExp("^(?:" + pattern + ")$", "u");
    matches[pattern] = cases.samples
      .map((sample, index) => (whole.test(sample) ? index : -1))
      .filter((index) => index >= 0);
  }
  const refused = {};
  for (const pattern of cases.refused) {
    refused[pattern] = compiles(pattern, "u");
  }
  process.stdout.write(JSON.stringify({
    samples: cases.samples,
    matches,
    refused_compiles_in_ecmascript: refused,
  }, null, 1).replace(/[^\x00-\x7e]/g, (unit) =>
    "\\u" + unit.charCodeAt(0).toString(16).padStart(4, "0")) + "\n");
});
