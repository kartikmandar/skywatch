"use strict";

globalThis.SkyWatchHorizonTrace = (() => {
  const radians = Math.PI / 180;
  const minimumProjection = Math.sin(8 * radians);
  const maximumCompassError = 12;
  const sampleWindow = 1200;
  const maximumAge = 800;
  const minimumSpan = 300;
  const minimumReadings = 4;
  const maximumHeadingSpread = 4;
  const maximumAltitudeSpread = 3;

  function wrapped(degrees) {
    return ((degrees % 360) + 360) % 360;
  }

  function angleDifference(degrees) {
    return wrapped(degrees + 180) - 180;
  }

  function within(value, minimum, maximum) {
    return Number.isFinite(value) && value >= minimum && value <= maximum;
  }

  function failure(reason) {
    return { ok: false, reason };
  }

  function sourceOf(event) {
    if (event.type === "deviceorientationabsolute") return "absolute";
    if (event.type === "deviceorientation" && "webkitCompassHeading" in event) return "webkit";
    return null;
  }

  function orientation(event, source, screenAngle) {
    if (screenAngle !== 0) return failure("portrait");
    const { alpha, beta, gamma } = event;
    if (!within(alpha, 0, 360) || !within(beta, -180, 180) || !within(gamma, -90, 90)
        || (source === "absolute" && event.absolute !== true)) {
      return failure("unavailable");
    }

    // The W3C Z-X-Y rotation applied to the camera direction (0, 0, -1).
    // The projected rear axis, not Euler alpha alone, defines the sightline.
    const a = alpha * radians;
    const b = beta * radians;
    const g = gamma * radians;
    const sinA = Math.sin(a);
    const cosA = Math.cos(a);
    const sinB = Math.sin(b);
    const cosB = Math.cos(b);
    const sinG = Math.sin(g);
    const cosG = Math.cos(g);
    const east = -cosA * sinG - sinA * sinB * cosG;
    const north = -sinA * sinG + cosA * sinB * cosG;
    const up = -cosB * cosG;
    const horizontal = Math.hypot(east, north);
    if (horizontal < minimumProjection) return failure("aim");
    // Up projected into the screen must point within 45° of its top.
    // Dividing by the projection length keeps this check independent of pitch.
    if (sinB < horizontal * Math.SQRT1_2) return failure("portrait");

    const rear = Math.atan2(east, north) / radians;
    const altitude = Math.atan2(up, horizontal) / radians;
    let heading = rear;
    let accuracy = null;
    if (source === "webkit") {
      const { webkitCompassHeading, webkitCompassAccuracy } = event;
      if (!within(webkitCompassHeading, 0, 360)
          || !within(webkitCompassAccuracy, 0, maximumCompassError)) {
        return failure("accuracy");
      }
      if (Math.abs(cosB) < minimumProjection) return failure("aim");
      // WebKit exposes Core Location's magnetic heading for the top edge
      // in portrait. The Euler angles provide only the offset from that
      // direction to the rear axis, so their arbitrary yaw cancels out.
      const top = Math.atan2(-sinA * cosB, cosA * cosB) / radians;
      heading = webkitCompassHeading + angleDifference(rear - top);
      accuracy = webkitCompassAccuracy;
    }
    return { ok: true, source, heading: wrapped(heading), altitude, accuracy };
  }

  function mean(samples) {
    return samples.reduce((sum, value) => sum + value, 0) / samples.length;
  }

  function spread(samples) {
    return Math.max(...samples) - Math.min(...samples);
  }

  function createTracker({ now = () => performance.now() } = {}) {
    let samples = [];
    let calibration = null;
    let lastProblem = "waiting";

    function push(event, screenAngle) {
      const source = sourceOf(event);
      if (!source) return; // A relative event must not displace a valid absolute stream.
      const reading = orientation(event, source, screenAngle);
      if (!reading.ok) {
        samples = [];
        lastProblem = reading.reason;
        if (reading.reason === "portrait") calibration = null;
        return;
      }
      if (samples.length && samples.at(-1).source !== source) samples = [];
      if (calibration && calibration.source !== source) calibration = null;
      const time = now();
      samples = samples.filter(sample => time - sample.time <= sampleWindow);
      samples.push({ ...reading, time });
    }

    function read() {
      const latest = samples.at(-1);
      if (!latest) return failure(lastProblem);
      const time = now();
      if (time - latest.time > maximumAge) return failure("waiting");
      const recent = samples.filter(sample => time - sample.time <= sampleWindow);
      if (recent.length < minimumReadings || latest.time - recent[0].time < minimumSpan) {
        return failure("waiting");
      }
      const bearings = recent.map(sample => angleDifference(sample.heading - latest.heading));
      const altitudes = recent.map(sample => sample.altitude);
      if (spread(bearings) > maximumHeadingSpread || spread(altitudes) > maximumAltitudeSpread) {
        return failure("motion");
      }
      return {
        ok: true,
        source: latest.source,
        heading: wrapped(latest.heading + mean(bearings)),
        altitude: mean(altitudes),
        accuracy: latest.accuracy === null ? null : Math.max(...recent.map(sample => sample.accuracy)),
      };
    }

    function calibrate(trueBearing) {
      if (!within(trueBearing, 0, 360) || trueBearing === 360) return failure("bearing");
      const reading = read();
      if (!reading.ok) return reading;
      calibration = { source: reading.source, offset: angleDifference(trueBearing - reading.heading) };
      return { ...reading, heading: trueBearing };
    }

    function sample() {
      const reading = read();
      if (!reading.ok) return reading;
      if (!calibration || calibration.source !== reading.source) return failure("uncalibrated");
      const heading = wrapped(reading.heading + calibration.offset);
      const azimuth = wrapped(Math.round(heading * 10) / 10);
      const altitude = Math.round(reading.altitude * 10) / 10 || 0;
      return { ...reading, heading: azimuth, altitude, point: [azimuth, altitude] };
    }

    function reset() {
      samples = [];
      calibration = null;
      lastProblem = "waiting";
    }

    return { push, read, calibrate, sample, reset };
  }

  return Object.freeze({ createTracker });
})();
