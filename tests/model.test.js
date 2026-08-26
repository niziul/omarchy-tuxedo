#!/usr/bin/env node
var assert = require("assert");
var M = require("../Model.js");

var failed = 0;

function test(name, fn) {
  try {
    fn();
    console.log("ok  " + name);
  } catch (err) {
    failed++;
    console.error("FAIL " + name);
    console.error("    " + err.message);
  }
}

test("parseScan returns empty on invalid json", function() {
  var empty = M.parseScan("not-json");
  assert.deepStrictEqual(empty.tasks, []);
  assert.strictEqual(empty.digestFired, false);
});

test("parseScan accepts a bounded scan payload", function() {
  var parsed = M.parseScan(JSON.stringify({
    tasks: [{ text: "buy milk", due: "2026-08-26T23:59", overdue: false, today: true }],
    overdueCount: 0,
    todayCount: 1,
    notify: [],
    doneTasks: [],
    digestFired: true
  }));
  assert.strictEqual(parsed.tasks.length, 1);
  assert.strictEqual(parsed.todayCount, 1);
  assert.strictEqual(parsed.digestFired, true);
});

test("filterList strips plus and empties", function() {
  assert.strictEqual(M.filterList(" +home, ,work "), "home,work");
});

test("shortLabel truncates long task text", function() {
  var label = M.shortLabel({ text: "x".repeat(80), due: "2026-08-26T18:00", allDay: false });
  assert.ok(label.indexOf("...") !== -1);
  assert.ok(label.length < 100);
});

if (failed) process.exit(1);
