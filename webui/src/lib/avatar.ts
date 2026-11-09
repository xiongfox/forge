// 由用户标识生成稳定且鲜明的头像底色。
//
// 需求：同一个人（同一 seed）在任何位置、任何会话都应得到同一颜色；不同人尽量区分开。
// 实现：对 seed 做多项式散列（h*31+c，与 Java String.hashCode 同型），再对调色板取模。
// 调色板刻意选高饱和、彼此可区分的色相，保证在小尺寸圆形头像上也不糊成一团。

const PALETTE = [
  "#6366F1", // indigo
  "#0EA5E9", // sky
  "#10B981", // emerald
  "#F59E0B", // amber
  "#EF4444", // red
  "#8B5CF6", // violet
  "#EC4899", // pink
  "#14B8A6", // teal
];

export function avatarColor(seed: string): string {
  let h = 0;
  for (let i = 0; i < seed.length; i++) h = (h * 31 + seed.charCodeAt(i)) >>> 0;
  return PALETTE[h % PALETTE.length];
}
