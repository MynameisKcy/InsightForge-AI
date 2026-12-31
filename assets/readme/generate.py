"""Generate the covers and data figures with python -m assets.readme.generate (Windows fonts)."""

import csv
from collections import Counter, defaultdict
from math import exp, sin
from pathlib import Path
from random import Random

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from tests.analysis_eval.cases import CASES
from utils.path_tool import get_abs_path

OUT = Path(get_abs_path("assets/readme"))
INK, WHITE, MUTED = "#09141e", "#eef8fa", "#b4c8d6"
MINT, BLUE, GOLD = "#76f1d9", "#86a6d3", "#ffbc63"
BOLD, MONO, NUM = "msyhbd.ttc", "consola.ttf", "seguisb.ttf"
S = 2


def box(x1, y1, x2, y2):
    return tuple(round(i * S) for i in (x1, y1, x2, y2))


def label(draw, x, y, value, size, color=WHITE, font="msyh.ttc", anchor="lm"):
    face = ImageFont.truetype(font, size * S)
    draw.text((x * S, y * S), value, font=face, fill=color, anchor=anchor)


def cover(compact=False):
    """Generate the data waves from the same three peaks on both layouts."""
    w, h = (640, 424) if compact else (1200, 394)
    im = Image.new("RGB", (w * S, h * S), "#071321")
    draw = ImageDraw.Draw(im)
    glows = Image.new("RGB", im.size)
    blur = ImageDraw.Draw(glows)
    rng = Random(42)
    ox, oy, k = (40, 192, 0.66) if compact else (310, 0, 1)

    def ridge(x, t):
        return (
            280
            + 115 * t
            + 20 * sin(x / 61 + 5 * t)
            - sum(
                a * exp(-(((x - c - v * t) / b) ** 2))
                for a, c, v, b in [(96, 377, 112, 83), (198, 620, -50, 102), (105, 871, -60, 75)]
            )
        )

    for _ in range(480):
        x, y = rng.uniform(0, w), rng.uniform(0, h)
        radius = rng.uniform(0.3, 1)
        draw.ellipse(
            box(x - radius, y - radius, x + radius, y + radius),
            fill=rng.choice(["#153355", "#1d4860", "#25516a"]),
        )
    for i in range(68):
        t = i / 67
        points = [
            (round((ox + x * k) * S), round((oy + ridge(x, t) * k) * S)) for x in range(0, 960, 2)
        ]
        intensity = 0.55 + 0.45 * sin(t * 13 + 1)
        rgb = (17 + 39 * (1 - t), 80 + 152 * (1 - t), 217)
        color = tuple(int(c * intensity) for c in rgb)
        draw.line(points, color, 1)
        blur.line(points, color, 2 * S)
    for x in (368, 623, 850):
        px, py = ox + x * k, oy + ridge(x, 0) * k
        draw.line(box(px, py - 36 * k, px, py + 100 * k), "#356378", S)
        for layer, radius, color in [
            (blur, 13, GOLD),
            (draw, 8, "#713f25"),
            (draw, 5, GOLD),
            (draw, 2, WHITE),
        ]:
            r = radius * k
            layer.ellipse(box(px - r, py - r, px + r, py + r), fill=color)
    light = np.array(glows.filter(ImageFilter.GaussianBlur(12 * S)), dtype=np.float32)
    field = np.asarray(im).astype(np.float32) + 0.43 * light
    y, x = np.ogrid[: h * S, : w * S]
    fade = np.clip((y / S - 178) / 65 if compact else (x / S - 410) / 245, 0, 1).astype(np.float32)[
        :, :, None
    ]
    im = Image.fromarray(
        np.clip(field * fade + (1 - fade) * np.array([7, 19, 33], dtype=np.float32), 0, 255).astype(
            "uint8"
        )
    )
    draw = ImageDraw.Draw(im)
    left, top = (32, 45) if compact else (60, 82)
    for i, c in enumerate(["#208f95", "#34deca", "#96f9e4"]):
        cy = top + 8 - 10 * i
        points = [(0, 0), (20, -10), (40, 0), (20, 10)]
        draw.polygon(
            [((left + x) * S, (cy + y) * S) for x, y in points],
            fill=c,
            outline="#071321",
            width=2 * S,
        )
    label(draw, left + 57, top, "MULTI-AGENT  DATA  ANALYSIS", 18, "#9be4dc", "consola.ttf")
    size = 68 if compact else 79
    title_y = top + 78 if compact else top + 85
    title_font = "segoeuib.ttf"
    label(draw, left - 4, title_y, "InsightForge", size, WHITE, title_font)
    tw = ImageFont.truetype(title_font, size * S).getlength("InsightForge") / S
    label(draw, left + tw + 13, title_y, "AI", size, MINT, title_font)
    label(
        draw,
        left,
        title_y + (74 if compact else 89),
        "用自然语言查数、绘图，核对分析结论",
        26 if compact else 27,
    )
    im.save(OUT / ("cover-mobile.webp" if compact else "cover.webp"), lossless=True, method=5)


def sales_totals():
    totals = defaultdict(Counter)
    path = get_abs_path("tests/analysis_eval/fixtures/sales.csv")
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            year, month, _ = map(int, row["订单日期"].split("-"))
            totals[year][month] += int(row["数量"]) * int(row["单价"])
    return totals[2024], totals[2025]


def sales():
    before, after = sales_totals()
    # Compare the peak month against the same month. Missing buckets are never shown as zero.
    peak = max(after, key=after.get)
    annual = after.total() - before.total()
    change = after[peak] - before[peak]
    assert peak in before and 0 < change < annual
    share = change / annual
    im = Image.new("RGB", (1152 * S, 442 * S), INK)
    draw = ImageDraw.Draw(im)
    draw.rectangle(box(788, 0, 1152, 442), fill="#0d1d28")
    label(draw, 36, 47, "月度销售额", 27, WHITE, BOLD)
    label(draw, 190, 49, "万元", 20, MUTED)
    for year, x, c in [(2024, 522, BLUE), (2025, 642, MINT)]:
        draw.rounded_rectangle(box(x, 40, x + 15, 55), 4, fill=c)
        label(draw, x + 26, 48, str(year), 21, WHITE, NUM)
    limit = max(max(before.values()), max(after.values()))
    scale = 238 / limit
    for tick in range(0, limit // 10000 + 1, 10):
        y = 337 - tick * 10000 * scale
        label(draw, 57, y, str(tick), 18, MUTED, MONO, "rm")
        draw.line(box(70, y, 752, y), fill="#2b3c4b", width=2)
    for month in range(1, 13):
        x = 100 + (month - 1) * 56.4
        label(draw, x, 362, f"{month:02}", 20, GOLD if month == peak else WHITE, MONO, "mm")
        for xs, series, c in [(x - 10, before, BLUE), (x + 10, after, MINT)]:
            if month not in series:
                label(draw, xs, 325, "×", 22, GOLD, NUM, "mm")
                continue
            y = 337 - series[month] * scale
            draw.rounded_rectangle(box(xs - 8, y, xs + 8, 337), radius=3 * S, fill=c)
            if month == peak and series is after:
                draw.rectangle(box(xs - 8, y, xs + 8, y + 5), fill=GOLD)
                label(draw, xs + 19, y + 3, f"{series[month] / 1e4:.2f}", 22, GOLD, NUM)
    label(draw, 36, 407, "×", 24, GOLD, NUM)
    label(draw, 62, 408, "该月没有订单记录", 18, MUTED)
    label(draw, 747, 408, "sales.csv", 18, MUTED, MONO, "rm")
    mobile = Image.new("RGB", (788 * S, 712 * S), "#0d1d28")
    mobile.paste(im, (0, 0))
    md = ImageDraw.Draw(mobile)
    circle = box(44, 476, 244, 676)
    md.ellipse(circle, outline="#28414f", width=16 * S)
    md.arc(circle, start=-90, end=share * 360 - 90, fill=GOLD, width=16 * S)
    label(md, 144, 574, f"{share:.1%}", 45, WHITE, NUM, "mm")
    label(md, 308, 513, f"{peak} 月占全年净增额的比例", 31, WHITE, BOLD)
    label(md, 308, 583, f"{peak} 月净增额    {change / 1e4:.2f} 万元", 27, GOLD)
    label(md, 308, 636, f"全年净增额    {annual / 1e4:.2f} 万元", 27, MUTED)
    mobile.save(OUT / "sales-2025-mobile.webp", lossless=True)
    label(draw, 970, 47, f"{peak} 月占全年净增额的比例", 23, WHITE, BOLD, "mm")
    ring = box(871, 98, 1069, 296)
    draw.ellipse(ring, outline="#28414f", width=16 * S)
    draw.arc(ring, start=-90, end=share * 360 - 90, fill=GOLD, width=16 * S)
    label(draw, 970, 194, f"{share:.1%}", 45, WHITE, NUM, "mm")
    for i, (name, value) in enumerate([(f"{peak} 月净增额", change), ("全年净增额", annual)]):
        y = 347 + 44 * i
        label(draw, 826, y, name, 20, MUTED)
        label(draw, 1080, y, f"{value / 1e4:.2f}", 24, GOLD if i == 0 else WHITE, NUM, "rm")
        label(draw, 1090, y, "万", 19, MUTED)
    im.save(OUT / "sales-2025.webp", lossless=True)


def coverage():
    counts = Counter(c["category"] for c in CASES)
    items = {
        "basic": "基础查询",
        "aggregation": "指标聚合",
        "time": "时间分析",
        "group_compare": "分组对比",
        "anomaly": "异常分析",
        "multi_turn": "多轮追问",
        "non_sales": "非销售场景",
        "unanswerable": "不可回答",
        "join": "跨表观察",
    }
    assert counts.keys() == items.keys()
    im = Image.new("RGB", (1152 * S, 324 * S), INK)
    draw = ImageDraw.Draw(im)
    label(draw, 40, 45, "分析评测题库", 26, WHITE, BOLD)
    label(draw, 1110, 45, "EVALUATION   /   QUESTION BANK", 18, MINT, MONO, "rm")
    draw.line(box(40, 86, 1110, 86), fill="#2b4151", width=2)
    observed = sum(bool(c.get("observation")) for c in CASES)
    assert observed == counts["join"]
    label(draw, 40, 152, str(len(CASES)), 80, WHITE, NUM)
    label(draw, 147, 172, "题", 22, MUTED)
    label(draw, 43, 235, f"{len(CASES) - observed} 题计分", 21, MINT, BOLD)
    label(draw, 43, 275, f"{observed} 题单独观察", 21, GOLD)
    mobile = Image.new("RGB", (550 * S, 542 * S), INK)
    md = ImageDraw.Draw(mobile)
    label(md, 30, 41, f"分析评测题库   /   {len(CASES)} 题", 25, WHITE, BOLD)
    label(md, 520, 41, f"{observed} 题单独观察", 20, GOLD, anchor="rm")
    md.line(box(30, 78, 520, 78), fill="#2b4151", width=2)
    for i, (key, text) in enumerate(items.items()):
        x, y = 242 + 304 * (i // 3), 135 + 62 * (i % 3)
        count = counts[key]
        c = GOLD if key == "join" else MINT
        label(draw, x, y, text, 21)
        top = 113 + 48 * i
        label(md, 30, top, text, 21)
        for j in range(count):
            left = x + 117 + 11 * j
            draw.rounded_rectangle(box(left, y - 10, left + 7, y + 10), 4, fill=c)
            start = 175 + 28 * j
            md.rounded_rectangle(box(start, top - 10, start + 21, top + 10), 4, fill=c)
        label(draw, x + 260, y, str(count), 22, c, MONO, "rm")
        label(md, 520, top, str(count), 23, c, MONO, "rm")
    im.save(OUT / "coverage.webp", lossless=True)
    mobile.save(OUT / "coverage-mobile.webp", lossless=True)


if __name__ == "__main__":
    cover()
    cover(compact=True)
    sales()
    coverage()
