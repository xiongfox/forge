import { describe, it, expect } from "vitest";
import {
  commandScore, filterGrouped, flattenGroups, stepIndex, type CommandLike,
} from "./commandPalette";

// 命令面板的检索逻辑（纯函数）：排序稳定性与"分组不被搜索打散"是这里最容易被改坏的部分。
function cmd(id: string, title: string, group: string, keywords?: string): CommandLike {
  return { id, title, group, keywords };
}

const ITEMS: CommandLike[] = [
  cmd("new", "新建需求", "操作", "create requirement 创建"),
  cmd("focus", "进入专注模式", "操作", "focus 专注"),
  cmd("prompt", "提示词维护", "操作", "prompt 模板"),
  cmd("r1", "登录鉴权改造", "需求", "张三"),
  cmd("r2", "结算对账需求", "需求", "李四 对账"),
];

describe("commandScore：匹配分档", () => {
  it("完全相等 > 前缀 > 包含 > 别名 > 分组", () => {
    const item = cmd("x", "需求", "操作", "require");
    expect(commandScore(item, "需求")).toBe(100);
    expect(commandScore(cmd("x", "新建需求", "操作"), "新建")).toBe(80);
    expect(commandScore(cmd("x", "新建需求", "操作"), "需求")).toBe(60);
    expect(commandScore(item, "require")).toBe(40);
    expect(commandScore(item, "操作")).toBe(20);
    expect(commandScore(item, "毫不相关")).toBe(0);
  });

  it("大小写与首尾空格不影响匹配；空查询视为全匹配", () => {
    expect(commandScore(cmd("x", "Focus Mode", "操作"), "  FOCUS ")).toBe(80);
    expect(commandScore(cmd("x", "随便", "操作"), "   ")).toBe(1);
  });
});

describe("filterGrouped：过滤与分组", () => {
  it("空查询保持原始顺序并按相邻分组", () => {
    const groups = filterGrouped(ITEMS, "");
    expect(groups.map((g) => g.group)).toEqual(["操作", "需求"]);
    expect(groups[0].items.map((i) => i.id)).toEqual(["new", "focus", "prompt"]);
    expect(groups[1].items.map((i) => i.id)).toEqual(["r1", "r2"]);
  });

  it("查询命中标题时组内按得分排序，且同组不会被拆成多段", () => {
    const groups = filterGrouped(ITEMS, "需求");
    const flat = flattenGroups(groups);
    // 「新建需求」「结算对账需求」标题包含(60) → 排在只因分组名命中(20)的「登录鉴权改造」之前；
    // 需求组被整体拉进来（分组名参与匹配），但不会因此被拆成前后两段。
    expect(flat.map((i) => i.id)).toEqual(["new", "r2", "r1"]);
    expect(new Set(groups.map((g) => g.group)).size).toBe(groups.length);
  });

  it("别名（协作者 / 英文关键词）可命中", () => {
    expect(flattenGroups(filterGrouped(ITEMS, "张三")).map((i) => i.id)).toEqual(["r1"]);
    expect(flattenGroups(filterGrouped(ITEMS, "prompt")).map((i) => i.id)).toEqual(["prompt"]);
  });

  it("无匹配返回空数组（面板据此显示空态）", () => {
    expect(filterGrouped(ITEMS, "zzz-不存在")).toEqual([]);
  });

  it("同分项保持原始先后（列表不会因输入抖动）", () => {
    const flat = flattenGroups(filterGrouped(ITEMS, "模式"));
    expect(flat.map((i) => i.id)).toEqual(["focus"]);
  });
});

describe("stepIndex：键盘环移", () => {
  it("上下移动并在两端环绕", () => {
    expect(stepIndex(0, 1, 3)).toBe(1);
    expect(stepIndex(2, 1, 3)).toBe(0);
    expect(stepIndex(0, -1, 3)).toBe(2);
  });

  it("空列表恒为 0，避免负索引取到 undefined", () => {
    expect(stepIndex(0, 1, 0)).toBe(0);
    expect(stepIndex(5, -1, 0)).toBe(0);
  });
});
