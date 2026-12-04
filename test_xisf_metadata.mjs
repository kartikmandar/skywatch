import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
let chromium;
try {
  ({ chromium } = require("playwright"));
} catch (error) {
  if (error.code !== "MODULE_NOT_FOUND") throw error;
}

async function exerciseReader() {
  const { readMetadata, MAX_HEADER_BYTES } = globalThis.SkyWatchXisf;
  const encoder = new TextEncoder();
  const attachmentOffset = 4096;
  const attachmentSize = 10;
  const namespace = 'xmlns="http://www.pixinsight.com/xisf"';
  const wrap = (children, version = "1.0") =>
    `<?xml version="1.0" encoding="UTF-8"?><xisf ${namespace} version="${version}">${children}</xisf>`;
  const image = (children = "", location = `attachment:${attachmentOffset}:${attachmentSize}`) =>
    `<Image imageType="Light" location="${location}">${children}</Image>`;

  function check(condition, message) {
    if (!condition) throw new Error(message);
  }

  function file(xml, options = {}) {
    const header = typeof xml === "string" ? encoder.encode(xml) : xml;
    const preamble = new Uint8Array(16);
    preamble.set(encoder.encode(options.signature ?? "XISF0100"));
    const fields = new DataView(preamble.buffer);
    fields.setUint32(8, options.headerLength ?? header.length, true);
    fields.setUint32(12, options.reserved ?? 0, true);
    const padding = new Uint8Array(Math.max(0, attachmentOffset - preamble.length - header.length));
    return new Blob([preamble, header, padding, new Uint8Array(attachmentSize)]);
  }

  async function rejected(blob, message) {
    try {
      await readMetadata(blob);
    } catch (error) {
      check(message.test(error.message), `Unexpected error: ${error.message}`);
      return;
    }
    throw new Error(`Accepted a file that should fail with ${message}`);
  }

  const xml = wrap(`<Metadata><FITSKeyword name="INSTRUME" value="wrong scope"/></Metadata>${image(`
    <FITSKeyword name="OBJECT" value="'M 42 &amp; NGC 1976'"/>
    <FITSKeyword name="IMAGETYP" value="LIGHT"/>
    <FITSKeyword name="EXPOSURE" value="15.0"/>
    <FITSKeyword name="EXPOSURE" value="unwanted duplicate"/>
    <FITSKeyword name="OBSERVER" value="private"/>
    <FITSKeyword name="__proto__" value="private"/>
    <Property id="Observation:Object:Name" type="String">wrong fallback</Property>
    <Property id="Observation:Time:Start" type="TimePoint" value="2026-12-01T22:30:00Z"/>
    <Property id="Instrument:ExposureTime" type="Float32" value="120"/>
    <Property id="Instrument:Camera:Name" type="String" value="Détecteur"/>
    <Property id="Instrument:Filter:Name" type="String"><![CDATA[Dual & narrow]]></Property>
    <Property id="Observation:Location:Latitude" type="Float64" value="38"/>
  `)}`);
  const blob = file(xml);
  const headerEnd = 16 + encoder.encode(xml).length;
  const reads = [];
  const metadata = await readMetadata({
    size: blob.size,
    slice(start, end) {
      reads.push([start, end]);
      check(end <= headerEnd, "Reader requested bytes outside the header");
      return blob.slice(start, end);
    },
  });
  check(JSON.stringify(reads) === JSON.stringify([[0, 16], [16, headerEnd]]), "Incorrect byte ranges");
  const expected = { image_type: "Light", OBJECT: "'M 42 & NGC 1976'", IMAGETYP: "LIGHT", EXPOSURE: "15.0",
    "DATE-OBS": "2026-12-01T22:30:00Z", INSTRUME: "Détecteur", FILTER: "Dual & narrow" };
  check(Object.keys(metadata).length === Object.keys(expected).length &&
    Object.entries(expected).every(([key, value]) => metadata[key] === value), "Incorrect or excessive metadata");

  const plain = wrap(image());
  const fallback = await readMetadata(file(wrap(image(`
    <Property id="Observation:Object:Name" type="String">M 33</Property>
    <Property id="Instrument:ExposureTime" type="Float32" value="90.000"/>
  `))));
  check(fallback.OBJECT === "M 33" && fallback.EXPTIME === "90.000", "Missing fallback values");
  await rejected(file(plain, { signature: "NOTXISF1" }), /XISF 1\.0/);
  await rejected(file(plain, { reserved: 1 }), /preamble/);
  await rejected(file(plain, { headerLength: 64 }), /size/);
  await rejected(file(plain, { headerLength: MAX_HEADER_BYTES + 1 }), /size/);
  await rejected(file(plain, { headerLength: attachmentOffset + attachmentSize }), /size/);
  await rejected(file(new Uint8Array(65).fill(255)), /UTF-8/);
  await rejected(file(plain.replace("</Image>", "")), /invalid/);
  await rejected(file(wrap(image(), "1.1")), /1\.0/);
  await rejected(file(plain.replace("http://www.pixinsight.com/xisf", "urn:other")), /1\.0/);
  await rejected(file(wrap(`<Reference>${image()}</Reference>`)), /one top-level image/);
  await rejected(file(wrap(image() + image())), /one top-level image/);
  for (const location of ["inline:base64,AAAA", "embedded", "url(/unexpected)", "relative.xisb",
    `attachment:${attachmentOffset}:10&#10;`]) {
    await rejected(file(wrap(image("", location))), /attached image block/);
  }
  await rejected(file(wrap(image('<Data encoding="base64">AAAA</Data>'))), /attached image block/);
  for (const location of ["attachment:17:8", `attachment:${attachmentOffset}:0`,
    `attachment:${attachmentOffset}:11`, "attachment:9007199254740993:1",
    `attachment:${attachmentOffset}:9007199254740993`]) {
    await rejected(file(wrap(image("", location))), /outside the file/);
  }
  await rejected(file(`<!DOCTYPE xisf SYSTEM "/unexpected"><xisf ${namespace} version="1.0">` +
    `${image()}</xisf>`), /DOCTYPE/);
  await rejected(file(plain.replace("?><xisf", '?><?xml-stylesheet href="/unexpected"?><xisf')),
    /processing instruction/);
  const inert = await readMetadata(file(wrap(image(`
    <Property id="Instrument:Filter:Name" type="String" location="url(/unexpected)"/>
    <xi:include xmlns:xi="http://www.w3.org/2001/XInclude" href="/unexpected"/>
    <h:img xmlns:h="http://www.w3.org/1999/xhtml" src="/unexpected"/>
  `))));
  check(Object.keys(inert).length === 1 && inert.image_type === "Light", "Unexpected external metadata");
}

test("XISF metadata extraction in Chromium", { skip: !chromium && "Playwright is required." }, async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  const externalRequests = [];
  try {
    const page = await browser.newPage();
    await page.route("**/*", route => {
      const request = route.request();
      if (request.isNavigationRequest() && request.url() === "https://xisf.invalid/") {
        return route.fulfill({ contentType: "text/html", body: "<!doctype html><title>XISF tests</title>" });
      }
      externalRequests.push(request.url());
      return route.abort();
    });
    await page.goto("https://xisf.invalid/");
    const source = new URL("./skywatch_app/web_assets/xisf-metadata.js", import.meta.url);
    await page.addScriptTag({ path: fileURLToPath(source) });
    await page.evaluate(exerciseReader);
    assert.deepEqual(externalRequests, []);
  } finally {
    await browser.close();
  }
});
