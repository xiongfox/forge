import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MarkdownView } from "./MarkdownView";
import { setToken } from "../lib/api";

// 真实故障现场：调研产出里成片写 `![正面宽松廓形图](placeholder_front.jpg)`，
// 图片文件根本不存在 → 浏览器只有破图标。这里锁定「可加载 / 加载失败 / 无地址」三种呈现。
describe("MarkdownView 图片渲染", () => {
  it("可访问的图片地址渲染为 img，并保留 alt", () => {
    render(<MarkdownView content={"![版型图](https://example.com/a.png)"} />);
    const img = screen.getByRole("img") as HTMLImageElement;
    expect(img.tagName).toBe("IMG");
    expect(img.getAttribute("src")).toBe("https://example.com/a.png");
    expect(img.getAttribute("alt")).toBe("版型图");
  });

  it("加载失败后替换为「图片不可用」说明块，不再留下破图", () => {
    const { container } = render(
      <MarkdownView content={"## 清单\n\n![正面宽松廓形图](placeholder_front.jpg)"} />,
    );
    fireEvent.error(screen.getByRole("img"));

    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("图片不可用")).toBeTruthy();
    // alt 与原始地址都要可见，便于定位是哪一条引用失效
    expect(screen.getByText("正面宽松廓形图")).toBeTruthy();
    expect(screen.getByText("placeholder_front.jpg")).toBeTruthy();
  });

  it("没有地址的图片引用直接按不可用呈现（不发起请求）", () => {
    const { container } = render(<MarkdownView content={"![无地址]()"} />);
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("图片不可用")).toBeTruthy();
    expect(screen.getByText("无地址")).toBeTruthy();
  });

  it("正文其它内容不受图片兜底影响", () => {
    render(<MarkdownView content={"## 标题\n\n正文段落\n\n![a](x.png)"} />);
    fireEvent.error(screen.getByRole("img"));
    expect(screen.getByText("标题")).toBeTruthy();
    expect(screen.getByText("正文段落")).toBeTruthy();
  });
});

// forge-media:<id> 是系统抓取的素材：<img src="/api/media/id"> 发不出 Authorization 头
// （/api 全局受会话保护 → 401），所以必须走带鉴权的 fetch 再转 blob URL。
describe("MarkdownView 系统素材（forge-media:）", () => {
  const realFetch = globalThis.fetch;
  const realCreate = (URL as unknown as { createObjectURL?: () => string }).createObjectURL;

  beforeEach(() => {
    // jsdom 没有 createObjectURL：固定返回一个可断言的假地址
    (URL as unknown as { createObjectURL: () => string }).createObjectURL =
      () => "blob:forge-media";
  });

  afterEach(() => {
    globalThis.fetch = realFetch;
    (URL as unknown as { createObjectURL?: () => string }).createObjectURL = realCreate;
  });

  it("带 Bearer 头请求 /api/media 端点，成功后以 blob 显示并标注来源", async () => {
    // 令牌由 api 模块持有（模块级 _token），必须走 setToken 而不是直接写 localStorage
    setToken("tok-123");
    const fetchMock = vi.fn(async () => ({
      ok: true,
      blob: async () => new Blob(["x"], { type: "image/png" }),
    }));
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    render(
      <MarkdownView
        content={"![卫衣正面（来源：zhihu.com）](forge-media:7f3a21b9c0d4e5f6)"}
      />,
    );

    const img = await screen.findByRole("img");
    expect(img.getAttribute("src")).toBe("blob:forge-media");
    // 鉴权头是这条链路的命门：丢了就 401，图静默不显示
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/media/7f3a21b9c0d4e5f6");
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok-123");
    // 图注同时承担「标注来源」职责
    expect(screen.getByText("卫衣正面（来源：zhihu.com）")).toBeTruthy();
  });

  it("取图失败时显示缺图条并保留原始引用（而非派生地址）", async () => {
    globalThis.fetch = vi.fn(async () => ({ ok: false, status: 404 })) as unknown as typeof fetch;
    const { container } = render(
      <MarkdownView content={"![图（来源：a.com）](forge-media:deadbeef00112233)"} />,
    );

    await waitFor(() => expect(screen.getByText("图片不可用")).toBeTruthy());
    expect(container.querySelector("img")).toBeNull();
    // 排查时要看到正文原本写的是什么，不能是 /api/media/... 这种派生地址
    expect(screen.getByText("forge-media:deadbeef00112233")).toBeTruthy();
  });

  it("同一素材重复出现只请求一次（按内容寻址可长期缓存）", async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      blob: async () => new Blob(["y"], { type: "image/png" }),
    }));
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    render(
      <MarkdownView
        content={"![a](forge-media:aabbccdd11223344)\n\n![b](forge-media:aabbccdd11223344)"}
      />,
    );
    await waitFor(() => expect(screen.getAllByRole("img").length).toBe(2));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
