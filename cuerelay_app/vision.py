# -*- coding: utf-8 -*-
"""界面识别。

这里不使用任何模板文件，也不需要用户保存截图：算法直接在目标窗口的
客户区截图上寻找"输入框面板"和"发送按钮"，因此窗口缩放、DPI 变化、
会话切换导致的重排都不会让坐标失效。

三个核心判断：

1. 输入框是一块横向贯通的独立面板，上下各有一条方向相反的长横向边缘；
2. 发送按钮是输入框右下角区域里对比度最高、接近正方形的紧凑色块；
3. 粘贴/发送是否成功，用同一区域的像素变化来验证，而不是靠固定等待。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from .imaging import Bitmap

Color = tuple[int, int, int]


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def offset(self, dx: int, dy: int) -> "Rect":
        return Rect(self.left + dx, self.top + dy, self.right + dx, self.bottom + dy)

    def as_dict(self) -> dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "right": int(self.right),
            "bottom": int(self.bottom),
        }

    @classmethod
    def from_dict(cls, value: object) -> Optional["Rect"]:
        if not isinstance(value, dict):
            return None
        try:
            rect = cls(
                int(value["left"]),
                int(value["top"]),
                int(value["right"]),
                int(value["bottom"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if rect.width <= 0 or rect.height <= 0:
            return None
        return rect

    def scale_to(self, from_size: tuple[int, int], to_size: tuple[int, int]) -> "Rect":
        """把旧窗口尺寸下的矩形按比例映射到新尺寸。"""

        from_w, from_h = max(1, int(from_size[0])), max(1, int(from_size[1]))
        to_w, to_h = max(1, int(to_size[0])), max(1, int(to_size[1]))
        if from_w == to_w and from_h == to_h:
            return self
        sx = to_w / from_w
        sy = to_h / from_h
        return Rect(
            int(round(self.left * sx)),
            int(round(self.top * sy)),
            int(round(self.right * sx)),
            int(round(self.bottom * sy)),
        )


# ---------------------------------------------------------------------------
# 颜色工具
# ---------------------------------------------------------------------------


def _dist(a: Color, b: Color) -> int:
    """最大通道差，比欧氏距离更抗压缩噪声。"""

    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def trailing_chevron(bitmap: Bitmap, line: Rect) -> bool:
    """验证 OCR 尾部的 v 为扁平、向下收拢的菜单箭头，保留真实标题中的字母。"""
    h = line.height
    if h < 8 or line.right > bitmap.width or line.bottom > bitmap.height or line.top < 0:
        return False
    x0 = max(line.left, line.right - h)
    if line.right - x0 < 6:
        return False
    rows = []
    for y in range(line.top, line.bottom):
        bg = bitmap.lum(x0, y)
        ink = [x for x in range(x0+1, line.right) if abs(bitmap.lum(x,y)-bg) >= 72]
        if ink:
            rows.append((y, ink[-1]-ink[0]+1, ink[0]+ink[-1]))
    if len(rows) < 3:
        return False
    height = rows[-1][0] - rows[0][0] + 1
    width = max(row[1] for row in rows)
    return (height <= .46*h and width >= 1.35*height and rows[0][1] >= width*.7
            and rows[-1][1] <= width*.55 and abs(rows[-1][2]-rows[0][2]) <= 4)


def ink_ratio(bitmap: Bitmap, rect: "Rect", step: int = 3) -> float:
    """一块区域里"不是背景色"的像素占多少。

    用来判断侧边栏是展开还是收起：展开时那一竖条里有标题文字，收起时只剩
    一条图标栏，同一块区域几乎是纯背景。比找分隔线可靠——分隔线本来就不
    一定存在，找不到时退回按比例估宽度，结果就是"收起了却当成展开"。
    """

    left = max(0, int(rect.left))
    right = min(bitmap.width, int(rect.right))
    top = max(0, int(rect.top))
    bottom = min(bitmap.height, int(rect.bottom))
    if right <= left or bottom - top < 4:
        return 0.0
    step = max(1, int(step))
    points: list[Color] = []
    for y in range(top, bottom, step):
        for x in range(left, right, step):
            points.append(bitmap.rgb(x, y))
    if not points:
        return 0.0
    fill, _ = _modal(points)
    ink = sum(1 for point in points if _dist(point, fill) >= 40)
    return ink / len(points)


def _modal(points: Sequence[Color]) -> tuple[Color, float]:
    """返回出现最多的颜色，以及落在该颜色附近的样本比例。"""

    if not points:
        return ((0, 0, 0), 0.0)
    buckets: dict[tuple[int, int, int], int] = {}
    for red, green, blue in points:
        key = (red // 8, green // 8, blue // 8)
        buckets[key] = buckets.get(key, 0) + 1
    key = max(buckets, key=lambda item: buckets[item])

    total_r = total_g = total_b = 0
    count = 0
    for red, green, blue in points:
        if (red // 8, green // 8, blue // 8) == key:
            total_r += red
            total_g += green
            total_b += blue
            count += 1
    if count == 0:
        return ((0, 0, 0), 0.0)
    color = (total_r // count, total_g // count, total_b // count)
    near = sum(1 for point in points if _dist(point, color) <= 6)
    return color, near / len(points)


def _spread_xs(width: int, low: float, high: float, count: int) -> list[int]:
    left = int(width * low)
    right = int(width * high)
    return _spread_between(left, right, count, width)


def _spread_between(left: int, right: int, count: int, width: int) -> list[int]:
    if right - left < count or count < 2:
        return []
    step = max(1, (right - left) // (count - 1))
    values = {min(width - 2, max(1, left + index * step)) for index in range(count)}
    return sorted(values)


# ---------------------------------------------------------------------------
# 面板检测
# ---------------------------------------------------------------------------


def _find_panel(
    bitmap: Bitmap,
    xs: Sequence[int],
    y_start: int,
    y_end: int,
    min_height: int,
    max_height: int,
    min_share: float = 0.50,
    min_delta: int = 6,
    limit: int = 5,
) -> list[tuple[int, int, Color]]:
    """在竖直方向找方向相反的长横向边缘，按可信度返回候选面板。

    只返回一个候选时，容易把"两块内容之间的空白"当成面板：
    空白区域同样均匀，上下也各有一条边缘。调用方需要再用
    _edge_support 校验这两条边缘是否真的横贯整个面板。
    """

    height = bitmap.height
    if len(xs) < 5:
        return []
    y_start = max(2, int(y_start))
    y_end = min(height - 2, int(y_end))
    if y_end - y_start < min_height:
        return []

    need = max(4, int(len(xs) * 0.55))
    edges: list[tuple[int, int, int]] = []
    for y in range(y_start, y_end + 1):
        up = 0
        down = 0
        for x in xs:
            delta = bitmap.lum(x, y) - bitmap.lum(x, y - 1)
            if delta >= 5:
                up += 1
            elif delta <= -5:
                down += 1
        if up >= down:
            strong, weak, sign = up, down, 1
        else:
            strong, weak, sign = down, up, -1
        # 长边缘在多数采样列上方向一致；文字行两个方向都有，会被过滤掉。
        if strong >= need and strong >= 2 * weak + 1:
            edges.append((y, sign, strong))

    if len(edges) < 2:
        return []
    if len(edges) > 28:
        edges = sorted(edges, key=lambda item: item[2], reverse=True)[:28]
        edges.sort(key=lambda item: item[0])

    found: list[tuple[float, int, int, Color]] = []
    for index in range(len(edges) - 1):
        y_top, sign_top, strength_top = edges[index]
        for later in range(index + 1, len(edges)):
            y_bottom, sign_bottom, strength_bottom = edges[later]
            if sign_top == sign_bottom:
                continue
            panel_height = y_bottom - y_top
            if panel_height < min_height or panel_height > max_height:
                continue

            step = max(3, panel_height // 8)
            points: list[Color] = []
            for y in range(y_top + 5, y_bottom - 4, step):
                for x in xs:
                    points.append(bitmap.rgb(x, y))
            if len(points) < 16:
                continue
            inside, share = _modal(points)
            if share < min_share:
                continue

            if y_top >= 6:
                outer_y = y_top - 4
            else:
                outer_y = min(height - 1, y_bottom + 4)
            outer, _ = _modal([bitmap.rgb(x, outer_y) for x in xs])
            if _dist(inside, outer) < min_delta:
                continue

            score = (
                strength_top
                + strength_bottom
                + min(panel_height, 240) * 0.12
                + (y_bottom / height) * 10.0
            )
            found.append((score, y_top, y_bottom, inside))

    if not found:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return [(top, bottom, inside) for _score, top, bottom, inside in found[: max(1, limit)]]


def _edge_support(bitmap: Bitmap, y: int, left: int, right: int) -> float:
    """某一行在 [left, right] 上真的存在横向边缘的比例。"""

    if y < 1 or right - left < 12:
        return 0.0
    step = max(1, (right - left) // 32)
    up = down = total = 0
    for x in range(left + 2, right - 2, step):
        delta = bitmap.lum(x, y) - bitmap.lum(x, y - 1)
        total += 1
        if delta >= 4:
            up += 1
        elif delta <= -4:
            down += 1
    if not total:
        return 0.0
    return max(up, down) / total


def _horizontal_extent(
    bitmap: Bitmap,
    y: int,
    base: Color,
    seed_x: Optional[int] = None,
    tolerance: int = 10,
    patience: int = 8,
) -> tuple[int, int]:
    """从 seed_x 向两侧扩展，得到面板的左右边界。"""

    width = bitmap.width
    if y < 0 or y >= bitmap.height:
        return (0, width - 1)
    center = width // 2 if seed_x is None else max(1, min(width - 2, int(seed_x)))

    left = center
    misses = 0
    for x in range(center - 1, -1, -1):
        if _dist(bitmap.rgb(x, y), base) > tolerance:
            misses += 1
            if misses >= patience:
                break
        else:
            misses = 0
            left = x

    right = center
    misses = 0
    for x in range(center + 1, width):
        if _dist(bitmap.rgb(x, y), base) > tolerance:
            misses += 1
            if misses >= patience:
                break
        else:
            misses = 0
            right = x

    return left, right


def _panel_extent(
    bitmap: Bitmap,
    top: int,
    bottom: int,
    base: Color,
    seed_x: Optional[int] = None,
) -> tuple[int, int]:
    """在多行上取面板左右边界。

    只扫一行容易被输入框里的按钮或长文本截断（发送按钮正好在右侧），
    因此取多行的最外侧结果：左边界取最小，右边界取最大。
    """

    span = max(1, bottom - top)
    rows = []
    for ratio in (0.12, 0.32, 0.50, 0.68, 0.88):
        y = top + int(span * ratio)
        rows.append(min(bitmap.height - 1, max(0, y)))

    lefts: list[int] = []
    rights: list[int] = []
    for y in rows:
        left, right = _horizontal_extent(bitmap, y, base, seed_x=seed_x)
        lefts.append(left)
        rights.append(right)
    if not lefts:
        return 0, bitmap.width - 1
    return min(lefts), max(rights)


# ---------------------------------------------------------------------------
# 对外识别接口
# ---------------------------------------------------------------------------


def detect_panel_around(
    bitmap: Bitmap,
    seed_x: int,
    seed_y: int,
    probe_y: int = 0,
    tolerance: int = 12,
    max_scan: int = 460,
) -> Optional[Rect]:
    """从一个确定位于面板内部的点出发，向四周扩展到面板边界。

    已知"某个像素属于输入框"时，这比在整窗上猜面板稳得多：
    输入框宽窄、偏左偏右、窗口几栏布局，都不影响这一步。
    """

    width, height = bitmap.width, bitmap.height
    if width < 40 or height < 40:
        return None
    seed_x = max(1, min(width - 2, int(seed_x)))
    seed_y = max(1, min(height - 2, int(seed_y)))
    base = bitmap.rgb(seed_x, seed_y)

    # 横向用一条"干净"的行来量：种子行可能正好穿过文字或按钮，字符间隙会让
    # 扩展提前停下。多试几行取最宽的那次——被挡住的行只会更窄，不会更宽。
    rows: list[int] = []
    for delta in (0, -8, 8, -16, 16, -26, 26, -38, 38):
        candidate = int(probe_y or seed_y) + delta
        if 1 <= candidate < height - 1:
            rows.append(candidate)
    left, right = seed_x, seed_x
    for row in rows:
        if _dist(bitmap.rgb(seed_x, row), base) > tolerance:
            continue  # 这一行已经不在面板里了
        row_left, row_right = _horizontal_extent(bitmap, row, base, seed_x=seed_x, tolerance=tolerance)
        if row_left < left:
            left = row_left
        if row_right > right:
            right = row_right

    top = seed_y
    for y in range(seed_y - 1, max(0, seed_y - max_scan), -1):
        if _dist(bitmap.rgb(seed_x, y), base) > tolerance:
            top = y + 1
            break

    bottom = seed_y
    for y in range(seed_y + 1, min(height - 1, seed_y + max_scan)):
        if _dist(bitmap.rgb(seed_x, y), base) > tolerance:
            bottom = y - 1
            break

    if right - left < 120 or bottom - top < 30:
        return None
    return Rect(left, top, right + 1, bottom + 1)


def _ridge(value: int, before: int, after: int) -> bool:
    """细边框两侧可以是同一底色。兼容浅色阴影和深色描边。"""
    return (value <= min(before, after) - 5 or value >= max(before, after) + 5)


def outlined_composer(bitmap: Bitmap, bounds: tuple[int, int]) -> tuple[Optional[Rect], bool]:
    """从底部连续横线反推两侧边，再向上追踪顶边。残缺框只用于诊断。"""
    lo, hi = bounds
    h = bitmap.height
    span = hi - lo
    lum = bitmap.lum
    if span < 220 or h < 240:
        return None, False
    stride = max(4, span // 160)
    minimum = max(144, min(int(span * .25), 540))
    for bottom in range(h - 4, max(72, h - min(200, h // 4)), -1):
        start = None
        for x in range(lo + 2, hi + stride, stride):
            if x < hi and _ridge(lum(x, bottom), lum(x, bottom-3), lum(x, bottom+3)):
                if start is None:
                    start = x
                continue
            if start is None:
                continue
            a, b = start, x - stride
            start = None
            if b - a < minimum or abs((a+b) - (lo+hi)) > span * .48:
                continue
            # 圆角处横线比两侧窄，沿两端向外搜索同一高度上的竖线。
            def vertical(col, y):
                return _ridge(lum(col, y), lum(col-3, y), lum(col+3, y))

            def side(end, sign):
                best, hits = None, 0
                for offset in range(-stride, 82):
                    col = end + sign * offset
                    if not lo + 3 <= col < hi - 3:
                        continue
                    count = sum(vertical(col, bottom-d) for d in range(18, 64, 4))
                    if count > hits:
                        best, hits = col, count
                return best if hits >= 6 else None

            left, right = side(a, -1), side(b, 1)
            if left is None or right is None or right-left < 180:
                continue
            # 搜索同色面板的上缘，越过草稿文字，不能越过遮挡或卡片断层。
            probes = _spread_between(a+6, b-6, 17, bitmap.width)
            last = bottom - 32
            for y in range(bottom - 32, max(3, int(h*.24)), -1):
                if vertical(left, y) and vertical(right, y):
                    last = y
                if last - y > 75:
                    break
                if bottom-y >= 54 and sum(
                    _ridge(lum(col,y), lum(col,y-3), lum(col,y+3)) for col in probes
                ) >= 13:
                    # 横跨面板两侧的线属于前景窗口或分隔条。
                    if any(_ridge(lum(col,y), lum(col,y-3), lum(col,y+3))
                           for col in (left-16, right+16) if lo <= col < hi):
                        continue
                    return Rect(left, y, right+1, bottom+1), True
            if bottom - last >= 56:
                lower = Rect(left, last, right+1, bottom+1)
                slot = detect_send_slot(bitmap, lower)
                if slot and send_slot_kind(bitmap, slot) != SEND_SLOT_UNKNOWN:
                    return lower, False
    return None, False


def detect_composer(bitmap: Bitmap) -> Optional[Rect]:
    bounds = detect_chat_bounds(bitmap)
    box, complete = outlined_composer(bitmap, bounds)
    if box is not None:
        return box if complete else None
    return _filled_composer(bitmap, bounds)


def _filled_composer(bitmap: Bitmap, bounds: tuple[int, int]) -> Optional[Rect]:
    """识别对话输入框。返回客户区坐标系下的矩形。"""

    width, height = bitmap.width, bitmap.height
    if width < 360 or height < 320:
        return None

    # 采样列必须落在消息区内部：右侧一旦展开代码面板，输入框就不再居中，
    # 按整窗宽度取样会有一半落在面板上，边缘检测自然失败。
    chat_left, chat_right = bounds
    span = max(80, chat_right - chat_left)
    xs = _spread_between(
        chat_left + int(span * 0.16),
        chat_right - int(span * 0.16),
        11,
        width,
    )
    if len(xs) < 5:
        return None

    candidates = _find_panel(
        bitmap,
        xs,
        int(height * 0.42),
        height - 2,
        min_height=34,
        # 输入框是个矮面板。上限放宽到 28% 是为了容纳多行内容，
        # 但不能更大：否则"整个下半屏的空白"会被当成候选，把真正的输入框挤掉。
        max_height=int(height * 0.28),
        # 候选按"高度加分"排序，长条空白排在前面，真正的输入框往往在名单末尾。
        # 这里必须多留一些候选，交给下面的边缘校验去筛。
        limit=24,
    )
    min_width = int(span * 0.34)
    scored: list[tuple[float, int, int, int, int]] = []
    for top, bottom, inside in candidates:
        if bottom < int(height * 0.55):
            continue
        left, right = _panel_extent(bitmap, top, bottom, inside)
        if right - left < min_width:
            continue
        # 输入框是消息区里的一块面板，不可能从窗口左边一直铺到右边。
        # 少了这道校验，"下半屏的空白"会被当成输入框，点击位置就全错了。
        if left < chat_left - 8 or right > chat_right + 8:
            continue
        # 真正的面板上下两条边缘必须横贯面板本身，否则只是内容块之间的空白。
        if _edge_support(bitmap, top, left, right) < 0.60:
            continue
        if _edge_support(bitmap, bottom, left, right) < 0.60:
            continue
        # 输入框贴着窗口底部，而且是个矮面板：底边越靠下越像，高度越大越不像。
        score = (bottom / max(1, height)) * 100.0 - (bottom - top) * 0.08
        scored.append((score, top, bottom, left, right))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    _score, top, bottom, left, right = scored[0]
    return Rect(left, top, right + 1, bottom)


def detect_send_slot(bitmap: Bitmap, composer: Rect) -> Optional[Rect]:
    """在输入框右下角寻找发送按钮的方块，返回它的矩形。

    发送按钮是输入框里最靠右、最靠下的那个"实心圆"。
    旁边常有一个麦克风（细线条图标，填充率低）和若干文字按钮，
    所以除了位置，还要看形状：必须是接近正圆、内部被填满的色块。
    """

    if composer.width < 140 or composer.height < 42:
        return None

    roi_width = max(110, min(200, int(composer.width * 0.22)))
    roi_height = max(56, min(130, int(composer.height * 0.75)))
    left = max(composer.left + 4, composer.right - roi_width)
    top = max(composer.top + 4, composer.bottom - roi_height)
    # 识别出的输入框可能比真实面板矮一点，ROI 往下、往右各多留一点余量，
    # 否则按钮下半截被切掉，会退而选中旁边的麦克风。
    right = min(bitmap.width - 2, composer.right + 8)
    bottom = min(bitmap.height - 2, composer.bottom + 12)
    width = right - left
    height = bottom - top
    if width < 30 or height < 30:
        return None

    sample_right = min(composer.right - 8, composer.left + max(140, composer.width // 2))
    background_points: list[Color] = []
    for y in range(composer.top + 6, composer.bottom - 5, 5):
        for x in range(composer.left + 8, max(composer.left + 10, sample_right), 6):
            background_points.append(bitmap.rgb(x, y))
    if len(background_points) < 20:
        return None
    background, _ = _modal(background_points)

    mask = bytearray(width * height)
    for row in range(height):
        source_y = top + row
        base = row * width
        for column in range(width):
            if _dist(bitmap.rgb(left + column, source_y), background) >= 34:
                mask[base + column] = 1

    seen = bytearray(width * height)
    best: Optional[tuple[float, int, int, int, int]] = None

    for index in range(width * height):
        if not mask[index] or seen[index]:
            continue
        stack = [index]
        seen[index] = 1
        min_x = max_x = index % width
        min_y = max_y = index // width
        area = 0
        while stack:
            current = stack.pop()
            row, column = divmod(current, width)
            area += 1
            if column < min_x:
                min_x = column
            if column > max_x:
                max_x = column
            if row < min_y:
                min_y = row
            if row > max_y:
                max_y = row
            if column > 0 and mask[current - 1] and not seen[current - 1]:
                seen[current - 1] = 1
                stack.append(current - 1)
            if column < width - 1 and mask[current + 1] and not seen[current + 1]:
                seen[current + 1] = 1
                stack.append(current + 1)
            if row > 0 and mask[current - width] and not seen[current - width]:
                seen[current - width] = 1
                stack.append(current - width)
            if row < height - 1 and mask[current + width] and not seen[current + width]:
                seen[current + width] = 1
                stack.append(current + width)

        box_width = max_x - min_x + 1
        box_height = max_y - min_y + 1
        if box_width < 12 or box_height < 12 or box_width > 76 or box_height > 76:
            continue
        aspect = box_width / box_height
        # 发送按钮是实心圆；麦克风、加号这些细线条图标过不了这两关。
        if aspect < 0.72 or aspect > 1.4:
            continue
        fill = area / (box_width * box_height)
        if fill < 0.5:
            continue
        # 贴住 ROI 边缘的色块多半是输入框圆角外侧的背景，不能当成按钮。
        if min_x <= 0 or max_x >= width - 1 or min_y <= 0 or max_y >= height - 1:
            continue

        center_x = (min_x + max_x) / 2
        center_y = (min_y + max_y) / 2
        dx = (width - 1 - center_x) / width
        dy = (height - 1 - center_y) / height
        score = (1 - dx) * 0.55 + (1 - dy) * 0.55 + fill * 0.8 + (1 - abs(aspect - 1)) * 0.4
        if best is None or score > best[0]:
            best = (score, left + min_x, top + min_y, left + max_x + 1, top + max_y + 1)

    if best is None:
        return None
    return Rect(best[1], best[2], best[3], best[4])


def detect_send_button(bitmap: Bitmap, composer: Rect) -> Optional[tuple[int, int]]:
    """发送按钮的中心点。"""

    slot = detect_send_slot(bitmap, composer)
    return slot.center if slot is not None else None


SEND_SLOT_SEND = "send"
SEND_SLOT_PAUSE = "pause"
SEND_SLOT_MIC = "mic"
SEND_SLOT_UNKNOWN = "unknown"


def send_slot_kind(bitmap: Bitmap, slot: Rect) -> str:
    """方块里画的是发送箭头还是暂停双竖条。

    这个位置会随状态换图标：输入框有内容时是发送箭头，正在生成回答时是暂停键。
    两者外壳是同一个实心方块，尺寸和填充率完全一样，只能看里面的浅色字形：

    - 暂停是两根竖条，中间必然有一段空白列，左右两侧各有实心柱；
    - 发送箭头是「人字形 + 竖杆」，竖杆正好落在中间，中间列不会是空的。
    """

    width, height = slot.width, slot.height
    if width < 10 or height < 10:
        return SEND_SLOT_UNKNOWN

    points: list[Color] = []
    for y in range(slot.top, slot.bottom, 2):
        for x in range(slot.left, slot.right, 2):
            points.append(bitmap.rgb(x, y))
    fill, _ = _modal(points)

    # 逐列统计字形像素。留出 1/8 边距，避开方块自身的圆角和抗锯齿。
    margin_x = max(1, width // 8)
    margin_y = max(1, height // 8)
    columns = [0] * width
    for y in range(slot.top + margin_y, slot.bottom - margin_y):
        for x in range(slot.left + margin_x, slot.right - margin_x):
            if _dist(bitmap.rgb(x, y), fill) >= 60:
                columns[x - slot.left] += 1

    peak = max(columns) if columns else 0
    if peak < max(3, height // 4):
        return SEND_SLOT_UNKNOWN

    def covered(start: int, stop: int) -> bool:
        return any(columns[x] >= peak * 0.5 for x in range(max(0, start), min(width, stop)))

    # 暂停的两根竖条之间必然有一段空白列，且这段空白要跨过中心。
    # 直接量这段连续空列的宽度，比套一个固定的中间窗口更稳：竖条画得宽一点、
    # 窄一点都不会踩到边界上。
    quiet = peak * 0.16
    center = width // 2
    if columns[center] > quiet:
        return SEND_SLOT_SEND
    left = center
    while left > 0 and columns[left - 1] <= quiet:
        left -= 1
    right = center
    while right < width - 1 and columns[right + 1] <= quiet:
        right += 1
    gap = right - left + 1
    # 只有一两列空白多半是抗锯齿，不能当成暂停。
    if gap < 2:
        return SEND_SLOT_SEND
    if covered(0, left) and covered(right + 1, width):
        # 暂停键和麦克风在这个位置上是同一个方块、同样是"中间一段空"：
        # 麦克风画的是胶囊轮廓（左右两道竖边）+ 外面的两道弧，逐列统计出来
        # 跟两根竖条一模一样。实测把麦克风认成暂停键，点下去弹出了
        # 「Voice chat couldn't start」。
        #
        # 只能看**行**：暂停的两根竖条从上到下贯穿（所以靠下那一行还有墨迹），
        # 麦克风的胶囊只占中间一段，上面和下面都是空的。
        if _slot_rows_are_mic(bitmap, slot, fill, margin_x, margin_y):
            return SEND_SLOT_MIC
        return SEND_SLOT_PAUSE
    return SEND_SLOT_SEND


def _row_runs(bitmap: Bitmap, slot: Rect, fill: Color, margin_x: int, y: int) -> int:
    """某一行上有几段连续的墨迹。"""

    runs = 0
    inside = False
    for x in range(slot.left + margin_x, slot.right - margin_x):
        inked = _dist(bitmap.rgb(x, y), fill) >= 60
        if inked and not inside:
            runs += 1
            inside = True
        elif not inked:
            inside = False
    return runs


def _slot_rows_are_mic(
    bitmap: Bitmap, slot: Rect, fill: Color, margin_x: int, margin_y: int
) -> bool:
    """方块里的字形是不是一个麦克风。

    只看中间那几行有几段墨迹：暂停是两根竖条，无论横切哪一行都只有两段；
    麦克风是"胶囊轮廓 + 外面两道弧"，切过去会变成四段。实测真实界面上
    麦克风在正中间那一行是四段，暂停是两段。

    为什么不用"靠下那一行有没有墨迹"来判：暂停的两根竖条不一定会画满整个
    方块（不同缩放、不同版本留的边距不一样），拿它当判据会把真的暂停键
    判成麦克风，结果该等的时候不等。
    """

    inner_top = slot.top + margin_y
    inner_height = max(1, slot.height - 2 * margin_y)
    for fraction in (0.42, 0.5, 0.58):
        y = inner_top + int(inner_height * fraction)
        if _row_runs(bitmap, slot, fill, margin_x, y) >= 3:
            return True
    return False


def detect_panels(bitmap: Bitmap) -> list[int]:
    """窗口里所有稳定的竖直分隔线（升序）。

    侧边栏、消息区、右侧代码面板之间各有一条 1px 的明暗分隔线，几乎每个纵向位置
    都存在，所以按"出现次数接近峰值的那几列"来判定。滚动条、输入框边这些
    只在一小段高度上出现的线，出现次数远低于峰值，会被过滤掉。
    """

    width, height = bitmap.width, bitmap.height
    if width < 240 or height < 120:
        return []
    step_y = max(2, height // 48)
    counts: dict[int, int] = {}
    extremes = set()
    for y in range(4, height - 4, step_y):
        # 整行都要取：下面要比 row[x + 2]，只取到 width - 2 的话
        # 右边界的 x 会越界。全黑画面时 and 短路掩盖了这个错误，
        # 一旦右边缘附近真有亮列就会炸。
        row = [bitmap.lum(x, y) for x in range(0, width)]
        for x in range(40, width - 2):
            here = row[x]
            # 分隔线可能是 1px 也可能是 2px（不同缩放比例下不一样），
            # 所以比的是"线的左侧"和"线的右侧"，而不是紧挨着的两列。
            before, after = here - row[x - 1], here - row[x + 2]
            if (before >= 6 and after >= 6) or (before <= -6 and after <= -6):
                counts[x] = counts.get(x, 0) + 1
                if y < height*.24 or y > height*.94:
                    extremes.add(x)

    if not counts:
        return []
    peak = max(counts.values())
    if peak < max(3, (height // step_y) // 4):
        return []
    strong = sorted(x for x, hits in counts.items() if x in extremes and hits >= max(peak * 0.55, (height // step_y) * 0.42))
    # 相邻两列常常是同一条线的抗锯齿残留，合并成一个
    merged: list[int] = []
    for x in strong:
        if merged and x - merged[-1] <= 2:
            continue
        merged.append(x)
    return merged


def detect_chat_bounds(bitmap: Bitmap) -> tuple[int, int]:
    """消息区的左右边界。左侧是侧边栏，右侧可能是代码面板。"""

    width = bitmap.width
    dividers = detect_panels(bitmap)
    left = 0
    for x in dividers:
        if width * 0.09 <= x <= width * 0.49:
            left = x
            break
    right = width
    for x in dividers:
        if x > left + max(160, int(width * 0.06)):
            right = x
            break
    return left, right


def detect_sidebar_right(bitmap: Bitmap, limit: int = 0) -> Optional[int]:
    """侧边栏右边界的横坐标。找不到时返回 None，由调用方兜底。"""

    for x in detect_panels(bitmap):
        if limit and x >= limit:
            break
        if x >= bitmap.width * 0.09:
            return x
    return None


def detect_search_field(bitmap: Bitmap, sidebar_right: int) -> Optional[Rect]:
    """识别左侧边栏顶部的搜索框。找不到时返回 None，由锚点兜底。"""

    width, height = bitmap.width, bitmap.height
    limit = max(80, min(width - 20, int(sidebar_right)))
    xs = _spread_between(10, limit - 10, 9, width)
    if len(xs) < 5:
        return None

    candidates = _find_panel(
        bitmap,
        xs,
        3,
        int(height * 0.26),
        min_height=24,
        max_height=64,
        min_share=0.45,
        min_delta=5,
        limit=8,
    )
    if not candidates:
        return None

    # 搜索框永远在侧边栏最上方，所以按纵向位置取最靠上的候选。
    # 按打分排序会选中下面的会话行——它们同样是"一块均匀面板"。
    candidates.sort(key=lambda item: item[0])

    seed = (xs[0] + xs[-1]) // 2
    for top, bottom, inside in candidates:
        left, right = _panel_extent(bitmap, top, bottom, inside, seed_x=seed)
        if right - left < int(limit * 0.45):
            continue
        if _edge_support(bitmap, top, left, right) < 0.55:
            continue
        if _edge_support(bitmap, bottom, left, right) < 0.55:
            continue
        return Rect(left, top, right + 1, bottom)
    return None


# ---------------------------------------------------------------------------
# 结果校验
# ---------------------------------------------------------------------------


def mean_difference(first: Bitmap, second: Bitmap) -> float:
    """两张同尺寸截图的平均亮度差，用于判断界面是否发生变化。"""

    width = min(first.width, second.width)
    height = min(first.height, second.height)
    if width < 8 or height < 8:
        return 0.0
    step_x = max(1, width // 40)
    step_y = max(1, height // 20)
    total = 0
    count = 0
    for y in range(0, height, step_y):
        for x in range(0, width, step_x):
            total += abs(first.lum(x, y) - second.lum(x, y))
            count += 1
    return total / max(1, count)


def changed_ratio(first: Bitmap, second: Bitmap, delta: int = 8) -> float:
    """明显发生变化的采样点占比。

    短消息只占输入框很小一块，平均亮度差会被大片背景稀释到阈值以下，
    于是"粘贴成功"被误判成"没粘贴上"，触发重复粘贴。改成看变化点的占比，
    一小行文字也能被稳定识别出来，而光标闪烁只影响个别点，不会误报。
    """

    width = min(first.width, second.width)
    height = min(first.height, second.height)
    if width < 8 or height < 8:
        return 0.0
    step_x = max(1, width // 100)
    step_y = max(1, height // 50)
    changed = 0
    count = 0
    for y in range(0, height, step_y):
        for x in range(0, width, step_x):
            count += 1
            if abs(first.lum(x, y) - second.lum(x, y)) >= delta:
                changed += 1
    return changed / max(1, count)


def looks_changed(first: Optional[Bitmap], second: Optional[Bitmap], threshold: float = 3.0) -> bool:
    if first is None or second is None:
        return False
    # 0.5%：一行文字在一整块消息区里大约占 1%，而光标闪烁不到 0.1%。
    if changed_ratio(first, second) >= 0.005:
        return True
    return mean_difference(first, second) >= threshold
