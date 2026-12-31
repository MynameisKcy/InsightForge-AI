"""独立参考实现（oracle）：用 pandas 直接读冻结 fixture CSV 计算每题标准答案。

约束：不复用任何 agents/ 代码、不依赖 LLM；金额/百分比均保留足够精度，
展示层再按题目的展示位数舍入。
"""
from pathlib import Path

import pandas as pd

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _read(name: str) -> pd.DataFrame:
    return pd.read_csv(FIXTURES / name, encoding="utf-8")


def _sales() -> pd.DataFrame:
    df = _read("sales.csv")
    df["订单日期"] = pd.to_datetime(df["订单日期"])
    df["金额"] = df["数量"] * df["单价"]
    df["成本额"] = df["数量"] * df["成本"]
    return df


def _students() -> pd.DataFrame:
    df = _read("students.csv")
    df["成绩"] = pd.to_numeric(df["成绩"], errors="coerce")
    return df


def _hr() -> pd.DataFrame:
    return _read("hr.csv")


def _equipment() -> pd.DataFrame:
    return _read("equipment.csv")


# ── 通用结果构造 ──
def _scalar(value):
    return {"kind": "scalar", "value": value}


def _table(columns, rows):
    return {"kind": "table", "columns": columns, "rows": rows}


def _round_money(v):
    return round(float(v), 2)


# ── sales basic ──
def sales_row_count():
    return _scalar(len(_sales()))


def sales_region_count():
    return _scalar(int(_sales()["区域"].nunique()))


def sales_products_list():
    items = sorted(_sales()["产品"].unique().tolist())
    return _table(["产品"], [[p] for p in items])


def sales_date_range():
    df = _sales()
    return _table(["最早日期", "最晚日期"],
                  [[df["订单日期"].min().strftime("%Y-%m-%d"),
                    df["订单日期"].max().strftime("%Y-%m-%d")]])


def sales_east_count():
    df = _sales()
    return _scalar(int((df["区域"] == "华东").sum()))


# ── sales aggregation ──
def sales_total_amount():
    return _scalar(_round_money(_sales()["金额"].sum()))


def sales_avg_unit_price():
    return _scalar(round(float(_sales()["单价"].mean()), 2))


def sales_total_qty():
    return _scalar(int(_sales()["数量"].sum()))


def sales_max_order_amount():
    return _scalar(_round_money(_sales()["金额"].max()))


def sales_total_cost():
    return _scalar(_round_money(_sales()["成本额"].sum()))


def sales_avg_order_amount():
    return _scalar(_round_money(_sales()["金额"].mean()))


# ── sales time ──
def sales_sum_2025():
    df = _sales()
    return _scalar(_round_money(df[df["订单日期"].dt.year == 2025]["金额"].sum()))


def sales_sum_2024():
    df = _sales()
    return _scalar(_round_money(df[df["订单日期"].dt.year == 2024]["金额"].sum()))


def sales_yoy_2025():
    df = _sales()
    y25 = df[df["订单日期"].dt.year == 2025]["金额"].sum()
    y24 = df[df["订单日期"].dt.year == 2024]["金额"].sum()
    return _scalar(round(float((y25 - y24) / y24 * 100), 4))


def sales_top_region_2025():
    df = _sales()
    d = df[df["订单日期"].dt.year == 2025]
    g = d.groupby("区域")["金额"].sum().sort_values(ascending=False)
    return _scalar(str(g.index[0]))


def sales_jun_2025():
    df = _sales()
    d = df[(df["订单日期"].dt.year == 2025) & (df["订单日期"].dt.month == 6)]
    return _scalar(_round_money(d["金额"].sum()))


def sales_quarter_2024():
    df = _sales()
    d = df[df["订单日期"].dt.year == 2024].copy()
    d["季度"] = "Q" + d["订单日期"].dt.quarter.astype(str)
    g = d.groupby("季度")["金额"].sum().reindex(["Q1", "Q2", "Q3", "Q4"], fill_value=0)
    return _table(["季度", "销售额"], [[q, _round_money(g[q])] for q in g.index])


# ── sales group compare ──
def sales_region_ranking():
    g = _sales().groupby("区域")["金额"].sum().sort_values(ascending=False)
    return _table(["区域", "销售额"], [[k, _round_money(v)] for k, v in g.items()])


def sales_top_product():
    g = _sales().groupby("产品")["金额"].sum().sort_values(ascending=False)
    return _scalar(str(g.index[0]))


def sales_margin_ranking():
    df = _sales().drop_duplicates("产品").set_index("产品")
    margin = ((df["单价"] - df["成本"]) / df["单价"] * 100).sort_values(ascending=False)
    return _table(["产品", "毛利率"], [[k, round(float(v), 4)] for k, v in margin.items()])


def sales_category_count():
    g = _sales().groupby("类别", dropna=False).size().sort_values(ascending=False)
    rows = []
    for k, v in g.items():
        key = None if pd.isna(k) or k == "" else str(k)
        rows.append([key, int(v)])
    return _table(["类别", "订单数"], rows)


def sales_top_region_avg():
    g = _sales().groupby("区域")["金额"].mean().sort_values(ascending=False)
    return _scalar(str(g.index[0]))


def sales_least_qty_product():
    g = _sales().groupby("产品")["数量"].sum().sort_values(ascending=True)
    return _scalar(str(g.index[0]))


# ── sales anomaly ──
def _monthly_sales():
    df = _sales()
    m = df["订单日期"].dt.strftime("%Y-%m")
    return df.groupby(m)["金额"].sum().sort_index()


def sales_top_month():
    s = _monthly_sales()
    return _scalar(str(s.idxmax()))


def sales_top_month_amount():
    s = _monthly_sales()
    return _scalar(_round_money(s.max()))


def sales_anomaly_months():
    s = _monthly_sales()
    threshold = s.mean() * 2
    hit = s[s > threshold]
    return _table(["月份", "销售额"], [[k, _round_money(v)] for k, v in hit.items()])


def sales_top_order_region_product():
    df = _sales()
    row = df.loc[df["金额"].idxmax()]
    return _table(["区域", "产品"], [[str(row["区域"]), str(row["产品"])]])


# ── sales multi-turn derived ──
def sales_region_sum_2025():
    df = _sales()
    d = df[df["订单日期"].dt.year == 2025]
    g = d.groupby("区域")["金额"].sum().sort_values(ascending=False)
    return _table(["区域", "销售额"], [[k, _round_money(v)] for k, v in g.items()])


def sales_east_total():
    df = _sales()
    return _scalar(_round_money(df[df["区域"] == "华东"]["金额"].sum()))


def sales_east_quarter_table():
    df = _sales()
    d = df[df["区域"] == "华东"].copy()
    d["年份"] = d["订单日期"].dt.year
    d["季度"] = "Q" + d["订单日期"].dt.quarter.astype(str)
    g = d.groupby(["年份", "季度"])["金额"].sum()
    rows = [[int(y), q, _round_money(v)] for (y, q), v in g.items()]
    return _table(["年份", "季度", "销售额"], rows)


def sales_month_2025():
    df = _sales()
    d = df[df["订单日期"].dt.year == 2025]
    m = d["订单日期"].dt.strftime("%Y-%m")
    g = d.groupby(m)["金额"].sum().sort_index()
    return _table(["月份", "销售额"], [[k, _round_money(v)] for k, v in g.items()])


def sales_top3_months_2025():
    df = _sales()
    d = df[df["订单日期"].dt.year == 2025]
    m = d["订单日期"].dt.strftime("%Y-%m")
    g = d.groupby(m)["金额"].sum().sort_values(ascending=False).head(3)
    return _table(["月份", "销售额"], [[k, _round_money(v)] for k, v in g.items()])


def sales_product_sum():
    g = _sales().groupby("产品")["金额"].sum().sort_values(ascending=False)
    return _table(["产品", "销售额"], [[k, _round_money(v)] for k, v in g.items()])


def sales_quarter_region_2025_2024():
    df = _sales().copy()
    df["年份"] = df["订单日期"].dt.year
    df["季度"] = "Q" + df["订单日期"].dt.quarter.astype(str)
    g = df.groupby(["年份", "季度", "区域"])["金额"].sum()
    rows = [[int(y), q, r, _round_money(v)] for (y, q, r), v in g.items()]
    return _table(["年份", "季度", "区域", "销售额"], rows)


# ── students ──
def students_distinct_count():
    return _scalar(int(_students()["学生"].nunique()))


def students_top_class_avg():
    g = _students().groupby("班级")["成绩"].mean().sort_values(ascending=False)
    return _scalar(str(g.index[0]))


def students_math_avg():
    df = _students()
    return _scalar(round(float(df[df["科目"] == "数学"]["成绩"].mean()), 2))


def students_top_student_total():
    g = _students().fillna({"成绩": 0}).groupby("学生")["成绩"].sum().sort_values(ascending=False)
    return _scalar(str(g.index[0]))


# ── hr ──
def hr_top_dept_turnover():
    g = (_hr().groupby("部门")["是否离职"].mean() * 100).sort_values(ascending=False)
    return _scalar(str(g.index[0]))


def hr_overall_turnover():
    return _scalar(round(float(_hr()["是否离职"].mean() * 100), 4))


def hr_rd_avg_salary():
    df = _hr()
    return _scalar(round(float(df[df["部门"] == "研发部"]["月薪"].mean()), 2))


# ── equipment ──
def equip_row_count():
    return _scalar(len(_equipment()))


def equip_max_temp():
    return _scalar(round(float(_equipment()["温度"].max()), 2))


def equip_alert_count():
    df = _equipment()
    return _scalar(int((df["状态"] == "告警").sum()))


ORACLE_FUNCS = {
    name: fn for name, fn in globals().items()
    if callable(fn) and getattr(fn, "__module__", "") == __name__
    and not name.startswith("_") and name != "compute"
}


def compute(name: str):
    if name not in ORACLE_FUNCS:
        raise KeyError(f"未知 oracle: {name}")
    return ORACLE_FUNCS[name]()
