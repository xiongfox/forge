import React from "react";

interface ErrorBoundaryState {
  hasError: boolean;
  message?: string;
}

/**
 * 全局错误边界：任一组件渲染异常时不再整站白屏，而是展示可「重新加载页面」的恢复界面。
 * 关键场景：登录态下某组件崩溃时，用户至少有退出 / 刷新的入口，而不是卡在白屏。
 */
export class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  ErrorBoundaryState
> {
  state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { hasError: true, message: error.message };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    // 仅前端可见的兜底日志，便于定位是哪一处渲染崩溃
    console.error("[ErrorBoundary] 渲染异常已捕获:", error, info.componentStack);
  }

  private handleReload = () => {
    window.location.reload();
  };

  render() {
    if (this.state.hasError) {
      return (
        <div className="h-screen flex flex-col items-center justify-center gap-4 bg-background text-foreground p-8 text-center">
          <h2 className="text-lg font-semibold">页面出错了</h2>
          <p className="text-sm text-muted-foreground max-w-md break-words">
            {this.state.message || "发生未知错误"}
          </p>
          <button
            onClick={this.handleReload}
            className="px-4 py-2 rounded-md bg-primary text-primary-foreground text-sm"
          >
            重新加载页面
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}
