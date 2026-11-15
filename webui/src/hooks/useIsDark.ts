import { useEffect, useState } from "react";

/**
 * 读取当前是否为暗色主题。
 *
 * 主题由 App 以 `document.documentElement.classList.toggle("dark", …)` 落地，没有
 * Context 可用；这里用 MutationObserver 监听 html 的 class，保证弹窗内图表能跟着主题
 * 实时切换（mermaid 的 default 主题是浅色画布、深色文字，在暗色底上几乎不可读）。
 */
export function useIsDark(): boolean {
  const read = () =>
    typeof document !== "undefined" && document.documentElement.classList.contains("dark");
  const [dark, setDark] = useState(read);

  useEffect(() => {
    const el = document.documentElement;
    setDark(el.classList.contains("dark"));
    const ob = new MutationObserver(() => setDark(el.classList.contains("dark")));
    ob.observe(el, { attributes: true, attributeFilter: ["class"] });
    return () => ob.disconnect();
  }, []);

  return dark;
}
