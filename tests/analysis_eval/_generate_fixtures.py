"""一次性生成并冻结分析评测 fixtures（合成数据，年份写死，不依赖今天）。

生成后 CSV 提交入库，运行期不再执行本脚本；修改 fixture 会改变 oracle 结果，
需同步重生成 frozen_expected.json。
"""
import csv
import random
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _write(name, header, rows):
    FIXTURES.mkdir(parents=True, exist_ok=True)
    with open(FIXTURES / name, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def gen_sales():
    rng = random.Random(20250101)
    regions = ["华东", "华北", "华南", "西南"]
    products = {
        "云帆CRM标准版": (2000, 0.45, "软件"),
        "云帆CRM专业版": (5000, 0.50, "软件"),
        "数据洞察模块": (1500, 0.35, "软件"),
        "定制开发服务": (8000, 0.65, "服务"),
    }
    names = list(products)
    rows = []
    # 100 条常规订单，覆盖 2024/2025 两年
    for i in range(100):
        year = 2024 if i < 50 else 2025
        month = rng.randint(1, 12)
        day = rng.randint(1, 28)
        region = rng.choice(regions)
        product = rng.choice(names)
        price, cost_rate, category = products[product]
        qty = rng.randint(1, 10)
        cost = round(price * cost_rate, 2)
        # 2 条类别空值
        cat = "" if i in (7, 42) else category
        rows.append([f"{year}-{month:02d}-{day:02d}", region, product, cat, qty, price, cost])
    # 2025-06 明显尖峰：华东 数据洞察模块 20 条大批量订单
    for _ in range(20):
        day = rng.randint(1, 28)
        rows.append([f"2025-06-{day:02d}", "华东", "数据洞察模块", "软件",
                     rng.randint(12, 18), 1500, 525.0])
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    _write("sales.csv", ["订单日期", "区域", "产品", "类别", "数量", "单价", "成本"], rows)


def gen_students():
    rng = random.Random(20250202)
    classes = ["一班", "二班", "三班", "四班"]
    subjects = ["语文", "数学", "英语"]
    rows = []
    # 72 条有效成绩 + 4 条缺考空值 = 76 行
    for i in range(72):
        student = f"S{i // 2 + 1:02d}"
        cls = classes[(i // 2) % 4]
        subject = subjects[i % 3]
        term = "2024春" if i % 2 == 0 else "2024秋"
        score = rng.randint(55, 98)
        rows.append([student, cls, subject, term, score])
    for j, (cls, subject) in enumerate([("一班", "数学"), ("二班", "英语"), ("三班", "语文"), ("四班", "数学")]):
        rows.append([f"S{90 + j}", cls, subject, "2024秋", ""])
    _write("students.csv", ["学生", "班级", "科目", "学期", "成绩"], rows)


def gen_hr():
    rng = random.Random(20250303)
    depts = {
        "研发部": (0.08, 15000, 30000),
        "市场部": (0.15, 9000, 20000),
        "销售部": (0.30, 7000, 18000),
        "运营部": (0.12, 8000, 16000),
        "财务部": (0.05, 9000, 18000),
    }
    names = list(depts)
    rows = []
    for i in range(100):
        dept = names[i % len(names)]
        rate, lo, hi = depts[dept]
        tenure = rng.randint(1, 15)
        salary = rng.randint(lo, hi)
        left = 1 if rng.random() < rate else 0
        rows.append([dept, tenure, salary, left])
    _write("hr.csv", ["部门", "司龄", "月薪", "是否离职"], rows)


def gen_equipment():
    rng = random.Random(20250404)
    devices = ["E-01", "E-02", "E-03", "E-04", "E-05"]
    rows = []
    for i in range(150):
        device = devices[i % len(devices)]
        day = 1 + i // 10
        hour = (i % 10) * 2
        temp = round(rng.uniform(42, 78), 1)
        if i % 37 == 0:
            temp = 93.5  # 明显高温尖峰
        status = "正常"
        if temp >= 90:
            status = "告警"
        elif i % 29 == 0:
            status = "离线"
        rows.append([device, f"2025-03-{day:02d} {hour:02d}:00:00", temp, status])
    _write("equipment.csv", ["设备号", "时间戳", "温度", "状态"], rows)


if __name__ == "__main__":
    gen_sales()
    gen_students()
    gen_hr()
    gen_equipment()
    print("fixtures generated in", FIXTURES)
