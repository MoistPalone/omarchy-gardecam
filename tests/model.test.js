"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const Model = require(path.join(__dirname, "..", "Model.js"));

// 1. Event parsing: ignores human log lines and malformed/unknown protocol input.
assert.equal(Model.parseEventLine("--- Connection attempt 1/2 ---"), null);
assert.equal(Model.parseEventLine("Sync plan: 5 file(s), ~40.0 MB"), null);
assert.equal(Model.parseEventLine("@@GARDECAM@@ not json"), null);
assert.equal(Model.parseEventLine('@@GARDECAM@@ {"event":"evil","cmd":"rm -rf /"}'), null);
assert.equal(Model.parseEventLine('@@GARDECAM@@ {"event":"stage","stage":"exploit"}'), null);
assert.equal(Model.parseEventLine("x".repeat(70000)), null);

const plan = Model.parseEventLine('@@GARDECAM@@ {"event":"plan","files":12,"megabytes":120.5,"already":60}');
assert.deepEqual(plan, { event: "plan", files: 12, megabytes: 120.5, already: 60 });

const progress = Model.parseEventLine(
  '@@GARDECAM@@ {"event":"progress","done":3,"total":12,"downloaded":3,"ok":true,"name":"bad<img src=x>.jpg"}'
);
assert.equal(progress.done, 3);
assert.equal(progress.total, 12);
assert.equal(progress.name, "bad<img src=x>.jpg"); // PlainText log sink keeps literal text

const stage = Model.parseEventLine('@@GARDECAM@@ {"event":"stage","stage":"restoring"}');
assert.deepEqual(stage, { event: "stage", stage: "restoring" });

// Numbers are bounded and coerced safely.
const bounded = Model.parseEventLine('@@GARDECAM@@ {"event":"complete","downloaded":-5,"failed":"abc","planned":9999999999,"done":2,"seconds":-1}');
assert.deepEqual(bounded, { event: "complete", downloaded: 0, failed: 0, planned: 1000000, done: 2, seconds: 0 });

// 2. cleanLine strips control characters and bounds length.
assert.equal(Model.cleanLine("hello\r\nworld\u0000\u0007\t!", 50), "hello world !");
assert.equal(Model.cleanLine("a".repeat(500), 20).length, 20);

// 3. plainSafe neutralizes markup-shaped strings for EVERY text format
// (PlainText, StyledText, AutoText) with no raw '<' or '>' characters left.
const evil = '<img src="https://example.invalid/tracker"><b onload="alert(1)">hi</b>&amp;\nnext';
const safe = Model.plainSafe(evil, 300);
assert.equal(safe.includes("<"), false, "no raw '<' allowed");
assert.equal(safe.includes(">"), false, "no raw '>' allowed");
assert.equal(safe.includes("\n"), false, "no raw newline allowed");
assert.ok(safe.includes("‹img"), "markup tag becomes inert text");

// 4. Tooltip sink regression: tooltipFor must never emit raw markup or newlines,
// even when phaseText carries attacker-controlled markup.
const tip = Model.tooltipFor({
  running: true,
  phaseText: '<img src="https://example.invalid/t"> "quoted" & \n injected',
  runningTemplate: "GardePro: %1 (home Wi-Fi paused)",
  idleText: "idle"
});
assert.equal(tip.includes("<"), false);
assert.equal(tip.includes(">"), false);
assert.equal(tip.includes("\n"), false);
assert.ok(tip.startsWith("GardePro: "));
assert.ok(tip.endsWith("(home Wi-Fi paused)"));

const failedTip = Model.tooltipFor({
  running: false,
  failed: true,
  failedText: '<svg onload=alert(1)>',
  idleText: "fallback"
});
assert.equal(failedTip.includes("<"), false);
assert.equal(failedTip.includes(">"), false);

// 5. Notification headline/body/argv helper regression (fed to omarchy-notification-send).
assert.equal(Model.safeHeadline("--exec rm -rf /", "GardePro").startsWith("--"), false);
assert.equal(Model.safeHeadline("<script>alert(1)</script>", "GardePro").includes("<"), false);
assert.equal(Model.safeHeadline("", "GardePro Fallback"), "GardePro Fallback");
assert.equal(Model.safeBody("--exec bash -c 'touch /tmp/pwned'", "fallback").startsWith("-"), false);
assert.equal(Model.safeBody("---u critical", "fallback").startsWith("-"), false);

for (const hostile of [
  '--exec bash -c "touch /tmp/pwned"',
  '--action Evil bash',
  '-u critical -g x',
  '<img src="https://example.invalid/x"> &amp; <b>bold</b>\nsecond line',
  '\x1b[31mred\x1b[0m\x07'
]) {
  const argv = Model.notificationArgs({
    headline: hostile,
    body: hostile,
    urgency: "normal",
    fallbackTitle: "GardePro sync failed",
    mediaDir: "/tmp/gardecam-test-media"
  });
  assert.deepEqual(argv.slice(0, 4), ["omarchy-notification-send", "--app-name", "GardePro", "-g"]);
  assert.equal(argv[5], "-u");
  assert.equal(argv[6], "normal");
  assert.equal(argv.length, 12);
  // The only "--exec" allowed in argv is the final delimiter at index 9.
  const execIndices = argv.map((a, i) => (a === "--exec" ? i : -1)).filter(i => i !== -1);
  assert.deepEqual(execIndices, [9], "no injected --exec in notification argv");
  assert.deepEqual(argv.slice(9), ["--exec", "xdg-open", "/tmp/gardecam-test-media"]);
  // Positional headline (index 7) and description (index 8) must not look like flags.
  assert.equal(argv[7].startsWith("-"), false, "headline must not start with '-'");
  assert.equal(argv[8].startsWith("-"), false, "body must not start with '-'");
  assert.equal(argv[7].includes("<"), false, "headline has no markup");
  assert.equal(argv[8].includes("<"), false, "body has no markup");
  assert.equal(argv[8].includes("\n"), false, "body is single-line");
}

// 6. pushLog: returns a new array reference, caps length, dedupes chatter, and
// never leaks BLE notification lines (which can carry Wi-Fi SSID/password JSON).
const before = ["one"];
const after = Model.pushLog(before, "two", 40);
assert.notEqual(before, after);
assert.deepEqual(before, ["one"]);
assert.deepEqual(after, ["one", "two"]);

let logs = [];
for (let i = 0; i < 50; i++) {
  logs = Model.pushLog(logs, '  [BLE] camera said: {"ssid":"CAM","pwd":"1234567890"}', 40);
}
assert.equal(logs.length, 0, "BLE credential lines must not appear in the popup log");

logs = Model.pushLog(logs, "ok line", 40);
logs = Model.pushLog(logs, "ok line", 40);
assert.deepEqual(logs, ["ok line"], "consecutive duplicates collapse");

for (let i = 0; i < 100; i++) logs = Model.pushLog(logs, "line " + i, 10);
assert.equal(logs.length, 10);
assert.equal(logs[logs.length - 1], "line 99");

// Protocol event lines never leak raw into visible logs even if handleLine routes them.
assert.deepEqual(Model.pushLog(["a"], '@@GARDECAM@@ {"event":"plan"}', 40), ["a"]);

console.log("All Model.js unit and security regression tests passed.");
