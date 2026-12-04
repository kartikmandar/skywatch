"use strict";

globalThis.SkyWatchXisf = (() => {
  const PREAMBLE_BYTES = 16;
  const MIN_HEADER_BYTES = 65;
  const MAX_HEADER_BYTES = 512 * 1024;
  const XISF_NAMESPACE = "http://www.pixinsight.com/xisf";
  const keywords = new Set([
    "IMAGETYP", "FRAME", "OBJECT", "FILTER", "EXPTIME", "EXPOSURE", "DATE-OBS",
    "INSTRUME", "DETECTOR", "OBS-ID", "FRAMEID", "FRAMENO", "DATASUM",
  ]);
  const propertyKeywords = new Map([
    ["Observation:Time:Start", "DATE-OBS"],
    ["Observation:Object:Name", "OBJECT"],
    ["Instrument:ExposureTime", "EXPTIME"],
    ["Instrument:Camera:Name", "INSTRUME"],
    ["Instrument:Filter:Name", "FILTER"],
  ]);

  function parseHeader(bytes) {
    let xml;
    try {
      xml = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    } catch {
      throw new Error("The XISF header is not valid UTF-8.");
    }
    // Keep declarations and processing instructions that could load resources out of the parser.
    if (/<!DOCTYPE\b|<\?(?!xml\s)/i.test(xml)) {
      throw new Error("XISF headers with a DOCTYPE or processing instruction are unsupported.");
    }
    const document = new DOMParser().parseFromString(xml, "application/xml");
    const root = document.documentElement;
    if (document.getElementsByTagNameNS("*", "parsererror").length) {
      throw new Error("The XISF XML header is invalid.");
    }
    if (root?.localName !== "xisf" || root.getAttribute("version") !== "1.0" ||
        (root.namespaceURI !== XISF_NAMESPACE && root.namespaceURI !== null)) {
      throw new Error("The XISF XML header must declare version 1.0.");
    }
    return root;
  }

  function imageAttachment(root, headerEnd, fileSize) {
    const images = Array.from(root.children).filter(element =>
      element.namespaceURI === root.namespaceURI && element.localName === "Image");
    if (images.length !== 1) throw new Error("Choose an XISF file with one top-level image.");

    const [image] = images;
    const location = image.getAttribute("location");
    const range = /^attachment:([0-9]+):([0-9]+)$/.exec(location || "");
    if (!range || range[0] !== location || Array.from(image.children).some(element =>
      element.namespaceURI === root.namespaceURI && element.localName === "Data")) {
      throw new Error("Choose an XISF file with an attached image block.");
    }
    const offset = Number(range[1]);
    const length = Number(range[2]);
    if (!Number.isSafeInteger(offset) || !Number.isSafeInteger(length) ||
        offset < headerEnd || length < 1 || length > fileSize - offset) {
      throw new Error("The XISF image attachment is outside the file.");
    }
    return image;
  }

  function collectMetadata(image) {
    const metadata = {};
    const properties = {};
    const imageType = image.getAttribute("imageType");
    if (imageType?.trim()) metadata.image_type = imageType;

    for (const element of image.children) {
      if (element.namespaceURI !== image.namespaceURI || element.childElementCount) continue;
      if (element.localName === "FITSKeyword") {
        const key = element.getAttribute("name");
        const value = element.getAttribute("value");
        if (keywords.has(key) && value?.trim() && metadata[key] === undefined) metadata[key] = value;
      } else if (element.localName === "Property" && !element.hasAttribute("location")) {
        const key = propertyKeywords.get(element.getAttribute("id"));
        if (!key || properties[key] !== undefined) continue;
        const value = element.getAttribute("value") ??
          (element.getAttribute("type") === "String" ? element.textContent : null);
        if (value?.trim()) properties[key] = value;
      }
    }

    for (const [key, value] of Object.entries(properties)) {
      if (metadata[key] === undefined && (key !== "EXPTIME" || metadata.EXPOSURE === undefined)) {
        metadata[key] = value;
      }
    }
    return metadata;
  }

  async function readMetadata(file) {
    const preamble = await file.slice(0, PREAMBLE_BYTES).arrayBuffer();
    if (preamble.byteLength !== PREAMBLE_BYTES ||
        String.fromCharCode(...new Uint8Array(preamble, 0, 8)) !== "XISF0100") {
      throw new Error("Choose an XISF 1.0 file.");
    }
    const fields = new DataView(preamble);
    if (fields.getUint32(12, true) !== 0) throw new Error("The XISF preamble is invalid.");
    const headerLength = fields.getUint32(8, true);
    const headerEnd = PREAMBLE_BYTES + headerLength;
    if (headerLength < MIN_HEADER_BYTES || headerLength > MAX_HEADER_BYTES || headerEnd > file.size) {
      throw new Error("The XISF XML header is truncated or outside the supported size.");
    }
    const header = await file.slice(PREAMBLE_BYTES, headerEnd).arrayBuffer();
    if (header.byteLength !== headerLength) throw new Error("The XISF XML header is truncated.");
    const image = imageAttachment(parseHeader(header), headerEnd, file.size);
    return collectMetadata(image);
  }

  return Object.freeze({ MAX_HEADER_BYTES, readMetadata });
})();
