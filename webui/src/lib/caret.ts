// 计算 textarea 中指定字符位置（caret）相对 textarea 可视区的坐标，
// 用于在选中文字处定位浮动「引用」按钮 / 弹窗。采用经典的 mirror-div 复刻技术：
// 用相同样式把 textarea 之前的文本渲染到一个隐藏 div，再用一个 span 标记目标位置，读取其 offset。

const COPY_PROPS = [
  "boxSizing",
  "width",
  "height",
  "overflowX",
  "overflowY",
  "borderTopWidth",
  "borderRightWidth",
  "borderBottomWidth",
  "borderLeftWidth",
  "paddingTop",
  "paddingRight",
  "paddingBottom",
  "paddingLeft",
  "fontStyle",
  "fontVariant",
  "fontWeight",
  "fontStretch",
  "fontSize",
  "lineHeight",
  "fontFamily",
  "textAlign",
  "textTransform",
  "textIndent",
  "letterSpacing",
  "wordSpacing",
  "tabSize",
] as const;

export interface CaretCoords {
  top: number;
  left: number;
  height: number;
}

export function getCaretCoordinates(
  element: HTMLTextAreaElement,
  position: number
): CaretCoords {
  const div = document.createElement("div");
  const style = div.style;
  const computed = window.getComputedStyle(element);

  COPY_PROPS.forEach((prop) => {
    style[prop] = computed[prop];
  });

  style.position = "absolute";
  style.visibility = "hidden";
  style.whiteSpace = "pre-wrap";
  style.wordWrap = "break-word";
  style.overflow = "hidden";

  div.textContent = element.value.substring(0, position);
  const span = document.createElement("span");
  span.textContent = element.value.substring(position) || ".";
  div.appendChild(span);

  document.body.appendChild(div);
  const coords: CaretCoords = {
    top: span.offsetTop + parseInt(computed.borderTopWidth || "0", 10),
    left: span.offsetLeft + parseInt(computed.borderLeftWidth || "0", 10),
    height: parseInt(computed.lineHeight || computed.fontSize || "16", 10) || 16,
  };
  document.body.removeChild(div);
  return coords;
}
