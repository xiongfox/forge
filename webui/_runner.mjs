import { JSDOM } from "jsdom";
import mermaid from "mermaid";
import { readFileSync } from "fs";
const idx = Number(process.argv[2]);
const blocks = JSON.parse(readFileSync("/tmp/mermaid_blocks.json","utf-8"));
const b = blocks[idx];
const dom = new JSDOM("<!DOCTYPE html><html><body></body></html>", { pretendToBeVisual: true });
global.window = dom.window; global.document = dom.window.document;
global.navigator = dom.window.navigator; global.DOMPurify = dom.window;
mermaid.initialize({ startOnLoad:false, securityLevel:"antiscript" });
try {
  await mermaid.parse(b.chart);
  console.log(`OK    ${b.src}`);
} catch(e){
  const msg=(e&&e.message)?e.message:String(e);
  console.log(`FAIL  ${b.src}`);
  console.log(`      ERROR: ${msg.split("\n")[0]}`);
}
