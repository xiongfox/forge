import "@testing-library/jest-dom";
import { afterEach } from "vitest";
import { cleanup } from "@testing-library/react";

// jsdom 不实现 scrollIntoView：组件里「编辑器展开后自动滚动定位」会抛
// TypeError 打断 render。补一个空实现，保持与浏览器一致的调用契约。
if (typeof Element !== "undefined" && !Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = function scrollIntoView() {};
}

// 显式清理：每个用例结束后卸载 RTL 渲染的组件，避免多测试文件共用同一 jsdom 上下文时
// 残留 DOM 造成「找到多个元素」类误判（单 fork 串行跑多个文件时尤其明显）。
afterEach(() => {
  cleanup();
});
