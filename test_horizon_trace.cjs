"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
require("./skywatch_app/web_assets/horizon-trace.js");

const { createTracker } = globalThis.SkyWatchHorizonTrace;

function absolute(alpha = 0, beta = 90, gamma = 0) {
  return { type: "deviceorientationabsolute", absolute: true, alpha, beta, gamma };
}

function webkit(alpha, beta, gamma, heading, accuracy = 8) {
  return { type: "deviceorientation", absolute: false, alpha, beta, gamma,
    webkitCompassHeading: heading, webkitCompassAccuracy: accuracy };
}

function tracker() {
  let time = 0;
  const trace = createTracker({ now: () => time });
  return { trace, advance: (milliseconds) => { time += milliseconds; } };
}

function hold(clock, event, screenAngle = 0) {
  for (let index = 0; index < 4; index += 1) {
    clock.trace.push(event, screenAngle);
    clock.advance(100);
  }
}

test("absolute rear projection handles cardinal headings, pitch, and roll", () => {
  for (const [heading, alpha] of [[0, 0], [90, 270], [180, 180], [270, 90]]) {
    const clock = tracker();
    hold(clock, absolute(alpha, 160));
    const reading = clock.trace.read();
    assert.equal(reading.source, "absolute");
    assert.equal(reading.heading, heading);
    assert.ok(Math.abs(reading.altitude - 70) < 0.0001);
  }
  const clock = tracker();
  hold(clock, absolute(0, 90, 30));
  assert.equal(clock.trace.read().heading, 330);
  assert.ok(Math.abs(clock.trace.read().altitude) < 0.0001);
});

test("WebKit uses the measured top compass direction and cancels arbitrary Euler yaw", () => {
  for (const yaw of [20, 200]) {
    const clock = tracker();
    hold(clock, webkit(yaw, 120, 0, 210));
    const reading = clock.trace.read();
    assert.equal(reading.source, "webkit");
    assert.equal(reading.heading, 30);
    assert.ok(Math.abs(reading.altitude - 30) < 0.0001);
    assert.equal(reading.accuracy, 8);
  }
  // Canting the phone around a level camera sightline makes its top reference measurable.
  const clock = tracker();
  hold(clock, webkit(0, 75, 90, 0));
  assert.equal(clock.trace.read().heading, 270);
  assert.ok(Math.abs(clock.trace.read().altitude) < 0.0001);
});

test("samples require a stable true-bearing calibration and wrap across north", () => {
  const clock = tracker();
  for (const yaw of [1, 359, 0, 0]) {
    clock.trace.push(absolute(yaw), 0);
    clock.advance(100);
  }
  assert.equal(clock.trace.read().heading, 0);
  assert.equal(clock.trace.sample().reason, "uncalibrated");
  assert.equal(clock.trace.calibrate(360).reason, "bearing");
  assert.equal(clock.trace.calibrate(3).heading, 3);
  assert.deepEqual(clock.trace.sample().point, [3, 0]);
  clock.advance(1300);
  assert.equal(clock.trace.sample().reason, "waiting");
  hold(clock, absolute(3.04, 100.14));
  assert.deepEqual(clock.trace.sample().point, [0, 10.1]);
});

test("rejects motion, landscape, face-down aims, and unreliable compass data", () => {
  const moving = tracker();
  for (const yaw of [0, 1, 2, 9]) {
    moving.trace.push(absolute(yaw), 0);
    moving.advance(100);
  }
  assert.equal(moving.trace.read().reason, "motion");
  const invalid = [
    [absolute(), 90, "portrait"],
    [absolute(0, -90), 0, "portrait"],
    [absolute(0, 0), 0, "aim"],
    [absolute(null), 0, "unavailable"],
    [webkit(0, 95, 0, 270), 0, "aim"],
    [webkit(0, 110, 0, 270, -1), 0, "accuracy"],
    [webkit(0, 110, 0, 270, 30), 0, "accuracy"],
  ];
  for (const [event, orientation, reason] of invalid) {
    const clock = tracker();
    hold(clock, absolute());
    clock.trace.calibrate(42);
    clock.trace.push(event, orientation);
    assert.equal(clock.trace.sample().reason, reason);
  }
});

test("relative readings never become a bearing and a source switch requires recalibration", () => {
  const clock = tracker();
  const relative = { ...absolute(), type: "deviceorientation", absolute: false };
  hold(clock, relative);
  assert.equal(clock.trace.calibrate(0).reason, "waiting");
  clock.trace.push({ ...absolute(), absolute: false }, 0);
  assert.equal(clock.trace.read().reason, "unavailable");

  for (let index = 0; index < 4; index += 1) {
    clock.trace.push(absolute(), 0);
    clock.trace.push(relative, 0);
    clock.advance(100);
  }
  assert.equal(clock.trace.calibrate(5).ok, true);
  hold(clock, webkit(0, 110, 0, 180));
  assert.equal(clock.trace.sample().reason, "uncalibrated");
  clock.trace.reset();
  assert.equal(clock.trace.read().reason, "waiting");
});
