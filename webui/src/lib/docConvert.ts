// 需求文档上传转换：把 docx / pdf / md / txt / csv / json 统一转换为 Markdown 字符串。
// 转换在浏览器侧完成（复用 mammoth / pdfjs-dist），后端只负责把得到的 Markdown 落盘为
// 「<需求名称>.md」。这样无需在服务端安装重量级文档解析依赖。
// mammoth / pdfjs 合计约 420KB，只在真正上传 docx/pdf 时动态加载，不进首屏 modulepreload。
// worker 只需 URL（轻量），运行时由 pdfToText 设置 GlobalWorkerOptions.workerSrc。
import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

export function getExt(name: string): string {
  const m = name.toLowerCase().match(/\.([a-z0-9]+)(?:\?.*)?$/);
  return m ? m[1] : "";
}

// ---- docx: mammoth 转 HTML，再经 DOMParser 转 Markdown（保留标题/列表/表格/强调等结构）----
function htmlToMarkdown(html: string): string {
  const doc = new DOMParser().parseFromString(html || "", "text/html");
  const blocks: string[] = [];
  const inline = (node: Node): string => {
    let out = "";
    node.childNodes.forEach((c) => {
      if (c.nodeType === Node.TEXT_NODE) {
        out += c.textContent || "";
      } else if (c.nodeType === Node.ELEMENT_NODE) {
        const e = c as Element;
        const t = e.tagName.toLowerCase();
        const inner = inline(e);
        if (t === "strong" || t === "b") out += `**${inner}**`;
        else if (t === "em" || t === "i") out += `*${inner}*`;
        else if (t === "code") out += "`" + inner + "`";
        else if (t === "a") out += `[${inner}](${e.getAttribute("href") || ""})`;
        else if (t === "br") out += "\n";
        else out += inner;
      }
    });
    return out;
  };
  const blockToMd = (el: Element): string => {
    const t = el.tagName.toLowerCase();
    if (t === "h1") return `# ${inline(el)}`;
    if (t === "h2") return `## ${inline(el)}`;
    if (t === "h3") return `### ${inline(el)}`;
    if (t === "h4") return `#### ${inline(el)}`;
    if (t === "h5") return `##### ${inline(el)}`;
    if (t === "h6") return `###### ${inline(el)}`;
    if (t === "p") return inline(el).trim();
    if (t === "pre") return "```\n" + (el.textContent || "") + "\n```";
    if (t === "blockquote") return "> " + inline(el).trim();
    if (t === "ul" || t === "ol") {
      return Array.from(el.children)
        .filter((li) => li.tagName.toLowerCase() === "li")
        .map((li) => `- ${inline(li).trim()}`)
        .join("\n");
    }
    if (t === "table") {
      const rows = Array.from(el.querySelectorAll("tr"));
      if (!rows.length) return "";
      const cell = (r: Element) =>
        Array.from(r.children)
          .map((c) => inline(c).trim().replace(/\n/g, " "))
          .join(" | ");
      const header = cell(rows[0]);
      const sep = header.split(" | ").map(() => "---").join(" | ");
      const body = rows.slice(1).map(cell);
      return [header, sep, ...body].join("\n");
    }
    return inline(el).trim();
  };
  doc.body.childNodes.forEach((n) => {
    if (n.nodeType === Node.ELEMENT_NODE) {
      const md = blockToMd(n as Element);
      if (md) blocks.push(md);
    }
  });
  return blocks.join("\n\n").trim() + "\n";
}

async function docxToMarkdown(ab: ArrayBuffer): Promise<string> {
  const mammoth = await import("mammoth");
  const res = await mammoth.convertToHtml({ arrayBuffer: ab });
  return htmlToMarkdown(res.value || "");
}

// ---- pdf: 逐页抽取文本 ----
async function pdfToText(ab: ArrayBuffer): Promise<string> {
  const pdfjsLib = await import("pdfjs-dist");
  pdfjsLib.GlobalWorkerOptions.workerSrc = workerUrl;
  const doc = await pdfjsLib.getDocument({ data: ab }).promise;
  let text = "";
  for (let i = 1; i <= doc.numPages; i++) {
    const page = await doc.getPage(i);
    const tc = await page.getTextContent();
    text += tc.items.map((it: any) => ("str" in it ? it.str : "")).join(" ") + "\n";
  }
  return text.trim() + "\n";
}

// 统一入口：返回 Markdown 字符串
export async function fileToMarkdown(file: File): Promise<string> {
  const ext = getExt(file.name);
  const ab = await file.arrayBuffer();
  if (ext === "docx") return docxToMarkdown(ab);
  if (ext === "pdf") return pdfToText(ab);
  const text = await file.text();
  // csv / json / jsonc 包进代码块，避免被当普通段落；其余（md/txt）原样保留
  if (ext === "csv" || ext === "json" || ext === "jsonc") {
    return "```" + ext + "\n" + text + "\n```\n";
  }
  return text;
}
