import { useEffect, useState } from "react";

/** 窄屏断点：与 Tailwind 的 md（768px）对齐。此宽度下侧栏从常驻列改为抽屉。 */
const MOBILE_QUERY = "(max-width: 767px)";

/**
 * 是否为窄屏视口。
 *
 * 供 App 决定侧栏形态：桌面常驻 300px；窄屏折叠为 56px 细轨，展开时浮层覆盖而不挤压主区。
 * 初始读取同步完成（避免首帧按桌面布局渲染后再跳变），后续监听 matchMedia 变化。
 */
export function useIsMobile(): boolean {
  const read = () =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia(MOBILE_QUERY).matches
      : false;
  const [mobile, setMobile] = useState(read);

  useEffect(() => {
    const mq = window.matchMedia(MOBILE_QUERY);
    const onChange = (e: MediaQueryListEvent) => setMobile(e.matches);
    setMobile(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  return mobile;
}

/**
 * 是否达到「三栏」所需宽度（与 Tailwind 的 lg=1024px 对齐）。
 *
 * 右侧「流程进度」栏固定 212px，左侧需求栏固定 300px：768–1023 区间若三栏并排，
 * 主区只剩 256–468px，实测卡片标题会逐字竖排、操作条折成 4 行。因此右栏只在 ≥1024
 * 渲染，此区间改用顶部工具条的前后环节按钮导航（信息可达，不消失）。
 */
const WIDE_QUERY = "(min-width: 1024px)";

export function useIsWide(): boolean {
  const read = () =>
    typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia(WIDE_QUERY).matches
      : true;
  const [wide, setWide] = useState(read);

  useEffect(() => {
    const mq = window.matchMedia(WIDE_QUERY);
    const onChange = (e: MediaQueryListEvent) => setWide(e.matches);
    setWide(mq.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  return wide;
}
