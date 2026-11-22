import { describe, it, expect } from "vitest";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

/**
 * 设计令牌守卫：把「字号下限 11px」「圆角只用 8/12/16 三档」从口头规范变成测试。
 *
 * 为什么值得写测试：这两条都是**只减不增**的收敛型规则——靠人记着必然回潮
 * （2026-11-18 收敛前，全站 9/10/10.5px 的写法有 93 处，而 index.css 里
 * 早就写着「字号下限 11px」；--radius 声明了 10px 却全仓零消费）。
 * 有了守卫，再写一个小字号就红。
 */

const SRC = join(process.cwd(), "src");

/** 正文三档 + 展示型（标题 / 大数字）。展示型不再细分，避免出现半档。 */
const ALLOWED_FONT_SIZES = new Set([11, 12, 13, 14, 15, 17, 18, 26]);
/** 圆角三档：控件 8 / 容器 12 / 浮层 16（另有 2px 的极小元素，单独允许）。 */
const ALLOWED_RADII = new Set([2, 8, 12, 16]);

function walk(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) walk(p, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name)) out.push(p);
  }
  return out;
}

const files = walk(SRC);

describe("设计令牌 · 字号", () => {
  it("任意字号只允许白名单取值（11/12/13 为主，14+ 仅展示型）", () => {
    const bad: string[] = [];
    for (const f of files) {
      const src = readFileSync(f, "utf-8");
      for (const m of src.matchAll(/text-\[([0-9.]+)px\]/g)) {
        const v = Number(m[1]);
        if (!ALLOWED_FONT_SIZES.has(v)) {
          bad.push(`${f.replace(SRC + "/", "")}: text-[${m[1]}px]`);
        }
      }
    }
    expect(bad).toEqual([]);
  });

  it("不存在小于 11px 的字号（index.css 声明的下限）", () => {
    const bad: string[] = [];
    for (const f of files) {
      const src = readFileSync(f, "utf-8");
      for (const m of src.matchAll(/text-\[([0-9.]+)px\]/g)) {
        if (Number(m[1]) < 11) bad.push(`${f.replace(SRC + "/", "")}: text-[${m[1]}px]`);
      }
    }
    expect(bad).toEqual([]);
  });
});

describe("设计令牌 · 圆角", () => {
  it("任意圆角只允许 8 / 12 / 16 三档（外加 2px 极小元素）", () => {
    const bad: string[] = [];
    for (const f of files) {
      const src = readFileSync(f, "utf-8");
      for (const m of src.matchAll(/rounded-\[([0-9.]+)px\]/g)) {
        const v = Number(m[1]);
        if (!ALLOWED_RADII.has(v)) {
          bad.push(`${f.replace(SRC + "/", "")}: rounded-[${m[1]}px]`);
        }
      }
    }
    expect(bad).toEqual([]);
  });

  it("index.css 不再声明零消费的 --radius（旧令牌与 Tailwind 默认档位各说各话）", () => {
    const css = readFileSync(join(SRC, "index.css"), "utf-8");
    expect(css).not.toMatch(/--radius:\s/);
  });
});
