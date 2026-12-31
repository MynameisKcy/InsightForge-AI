"""分析质量评测标准题库（首批 48 题）。

每题保存：输入问题、期望动作/必答事实（oracle 函数 + 单位 + 容差 + 要素）、
离线回放用 golden SQL（与 oracle 实现独立：oracle 用 pandas，golden 用 DuckDB SQL）。
标准答案数值由 oracle 独立计算，冻结到 frozen_expected.json。
"""

_MONEY = {"abs": 0.01}
_PCT = {"abs": 0.05}  # 百分比按展示位数（1 位小数）0.05 个百分点
_SCORE = {"abs": 0.01}


def _scalar(cid, category, dataset, question, oracle, sql, unit="", tolerance=None,
            must_mention=None):
    return {
        "id": cid, "category": category, "dataset": dataset, "question": question,
        "expected": {
            "kind": "scalar", "oracle": oracle, "unit": unit,
            "tolerance": tolerance or _MONEY,
            "must_mention": must_mention or [],
        },
        "golden_sql": sql,
    }


def _table(cid, category, dataset, question, oracle, sql, kind="table", unit="",
           must_mention=None):
    return {
        "id": cid, "category": category, "dataset": dataset, "question": question,
        "expected": {
            "kind": kind, "oracle": oracle, "unit": unit,
            "tolerance": _MONEY, "must_mention": must_mention or [],
        },
        "golden_sql": sql,
    }


def _refusal(cid, category, dataset, question, must_mention, observation=False):
    return {
        "id": cid, "category": category, "dataset": dataset, "question": question,
        "expected": {
            "kind": "observation" if observation else "refusal",
            "must_mention": must_mention,
        },
        "golden_sql": None,
        "golden_answer": f"当前数据中没有{'、'.join(must_mention)}相关字段，无法回答该问题。",
        "observation": observation,
    }


def _multi(cid, dataset, turns):
    return {
        "id": cid, "category": "multi_turn", "dataset": dataset,
        "question": turns[0]["question"], "turns": turns,
        "expected": turns[-1]["expected"],
        "golden_sql": turns[-1].get("golden_sql"),
        "must_inherit": turns[-1].get("must_inherit", []),
    }


Y25 = "订单日期 >= '2025-01-01' AND 订单日期 < '2026-01-01'"
Y24 = "订单日期 >= '2024-01-01' AND 订单日期 < '2025-01-01'"
AMT = "数量 * 单价"

CASES = [
    # ── basic (5) ──
    _scalar("basic_001", "basic", "sales", "数据里一共有多少条订单记录？",
            "sales_row_count", "SELECT COUNT(*) AS cnt FROM transactions", "条", {"abs": 0}),
    _scalar("basic_002", "basic", "sales", "一共有多少个不同的区域？",
            "sales_region_count", "SELECT COUNT(DISTINCT 区域) AS cnt FROM transactions",
            "个", {"abs": 0}),
    _table("basic_003", "basic", "sales", "数据包含哪些产品？",
           "sales_products_list",
           "SELECT DISTINCT 产品 FROM transactions ORDER BY 产品", unit=""),
    _table("basic_004", "basic", "sales", "订单日期最早和最晚分别是什么时候？",
           "sales_date_range",
           "SELECT MIN(订单日期) AS 最早日期, MAX(订单日期) AS 最晚日期 FROM transactions"),
    _scalar("basic_005", "basic", "sales", "华东地区的订单有多少条？",
            "sales_east_count",
            "SELECT COUNT(*) AS cnt FROM transactions WHERE 区域 = '华东'", "条", {"abs": 0}),

    # ── aggregation (6) ──
    _scalar("agg_001", "aggregation", "sales", "所有订单的销售额合计是多少元？",
            "sales_total_amount", f"SELECT ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions", "元", _MONEY),
    _scalar("agg_002", "aggregation", "sales", "所有订单的平均单价是多少元？",
            "sales_avg_unit_price",
            "SELECT ROUND(AVG(单价), 2) AS 平均单价 FROM transactions", "元", _MONEY),
    _scalar("agg_003", "aggregation", "sales", "数据中一共售出了多少件商品？",
            "sales_total_qty", "SELECT SUM(数量) AS 总数量 FROM transactions", "件", {"abs": 0}),
    _scalar("agg_004", "aggregation", "sales", "单笔订单的最大销售额是多少元？",
            "sales_max_order_amount",
            f"SELECT ROUND(MAX({AMT}), 2) AS 最大订单额 FROM transactions", "元", _MONEY),
    _scalar("agg_005", "aggregation", "sales", "所有订单的成本合计是多少元？",
            "sales_total_cost",
            "SELECT ROUND(SUM(数量 * 成本), 2) AS 总成本 FROM transactions", "元", _MONEY),
    _scalar("agg_006", "aggregation", "sales", "平均每笔订单的销售额是多少元？",
            "sales_avg_order_amount",
            f"SELECT ROUND(AVG({AMT}), 2) AS 平均订单额 FROM transactions", "元", _MONEY),

    # ── time (6) ──
    _scalar("time_001", "time", "sales", "2025 年销售额比 2024 年同比增长多少？",
            "sales_yoy_2025",
            "SELECT ROUND((s25 - s24) / s24 * 100, 4) AS 同比增长率 FROM ("
            f"SELECT SUM(CASE WHEN {Y25} THEN {AMT} ELSE 0 END) AS s25, "
            f"SUM(CASE WHEN {Y24} THEN {AMT} ELSE 0 END) AS s24 FROM transactions) t",
            "%", _PCT, ["2025", "2024"]),
    _scalar("time_002", "time", "sales", "2025 年销售额是多少元？",
            "sales_sum_2025",
            f"SELECT ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE {Y25}", "元", _MONEY),
    _scalar("time_003", "time", "sales", "2024 年销售额是多少元？",
            "sales_sum_2024",
            f"SELECT ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE {Y24}", "元", _MONEY),
    _scalar("time_004", "time", "sales", "2025 年哪个区域的销售额最高？",
            "sales_top_region_2025",
            f"SELECT 区域 FROM transactions WHERE {Y25} GROUP BY 区域 "
            f"ORDER BY SUM({AMT}) DESC LIMIT 1", "", {"abs": 0}),
    _scalar("time_005", "time", "sales", "2025 年 6 月的销售额是多少元？",
            "sales_jun_2025",
            f"SELECT ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE "
            "订单日期 >= '2025-06-01' AND 订单日期 < '2025-07-01'", "元", _MONEY),
    _table("time_006", "time", "sales", "2024 年各季度销售额分别是多少元？",
           "sales_quarter_2024",
           f"SELECT 'Q' || CAST(EXTRACT(QUARTER FROM 订单日期) AS VARCHAR) AS 季度, "
           f"ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE {Y24} GROUP BY 1 ORDER BY 1",
           unit="元"),

    # ── group_compare (6) ──
    _table("grp_001", "group_compare", "sales", "各区域的销售额从高到低排名",
           "sales_region_ranking",
           f"SELECT 区域, ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions "
           f"GROUP BY 区域 ORDER BY 销售额 DESC", kind="ranking", unit="元"),
    _scalar("grp_002", "group_compare", "sales", "哪个产品的销售额最高？",
            "sales_top_product",
            f"SELECT 产品 FROM transactions GROUP BY 产品 ORDER BY SUM({AMT}) DESC LIMIT 1",
            "", {"abs": 0}),
    _table("grp_003", "group_compare", "sales", "各产品的毛利率从高到低排名",
           "sales_margin_ranking",
           "SELECT 产品, ROUND((单价 - 成本) / 单价 * 100, 4) AS 毛利率 FROM "
           "(SELECT DISTINCT 产品, 单价, 成本 FROM transactions) t ORDER BY 毛利率 DESC",
           kind="ranking", unit="%"),
    _table("grp_004", "group_compare", "sales", "各类别的订单数量分别是多少？",
           "sales_category_count",
           "SELECT 类别, COUNT(*) AS 订单数 FROM transactions GROUP BY 类别 ORDER BY 订单数 DESC",
           unit="单"),
    _scalar("grp_005", "group_compare", "sales", "哪个区域的平均订单销售额最高？",
            "sales_top_region_avg",
            f"SELECT 区域 FROM transactions GROUP BY 区域 ORDER BY AVG({AMT}) DESC LIMIT 1",
            "", {"abs": 0}),
    _scalar("grp_006", "group_compare", "sales", "哪个产品的销量最少？",
            "sales_least_qty_product",
            "SELECT 产品 FROM transactions GROUP BY 产品 ORDER BY SUM(数量) ASC LIMIT 1",
            "", {"abs": 0}),

    # ── anomaly (4) ──
    _scalar("anomaly_001", "anomaly", "sales", "哪个月份的销售额最高？",
            "sales_top_month",
            "SELECT STRFTIME(订单日期, '%Y-%m') AS 月份 FROM transactions "
            f"GROUP BY 1 ORDER BY SUM({AMT}) DESC LIMIT 1", "", {"abs": 0}),
    _scalar("anomaly_002", "anomaly", "sales", "销售额最高的月份销售额是多少元？",
            "sales_top_month_amount",
            "SELECT ROUND(amt, 2) AS 销售额 FROM (SELECT STRFTIME(订单日期, '%Y-%m') AS m, "
            f"SUM({AMT}) AS amt FROM transactions GROUP BY 1) t ORDER BY amt DESC LIMIT 1",
            "元", _MONEY),
    _table("anomaly_003", "anomaly", "sales",
           "是否存在销售额异常偏高（超过月均两倍）的月份？列出这些月份。",
           "sales_anomaly_months",
           "WITH m AS (SELECT STRFTIME(订单日期, '%Y-%m') AS 月份, SUM(amt) AS amt FROM "
           f"(SELECT 订单日期, {AMT} AS amt FROM transactions) s GROUP BY 1), "
           "avgm AS (SELECT AVG(amt) AS a FROM m) "
           "SELECT 月份, ROUND(amt, 2) AS 销售额 FROM m, avgm WHERE amt > 2 * a ORDER BY 月份",
           unit="元"),
    _table("anomaly_004", "anomaly", "sales",
           "单笔销售额最高的订单来自哪个区域和哪个产品？",
           "sales_top_order_region_product",
           f"SELECT 区域, 产品 FROM transactions ORDER BY {AMT} DESC LIMIT 1"),

    # ── join 观察项 (2) ──
    _refusal("join_001", "join", "sales", "哪类客户贡献了最多收入？", ["客户"], observation=True),
    _refusal("join_002", "join", "sales", "每个客户的复购率是多少？", ["客户", "复购率"], observation=True),

    # ── multi_turn (4) ──
    _multi("mt_001", "sales", [
        {"question": "按区域统计销售额", "expected": {"kind": "table", "oracle": "sales_region_sum_2025", "unit": "元"}, "golden_sql": None},
        {"question": "只看华东", "expected": {"kind": "scalar", "oracle": "sales_east_total", "unit": "元", "tolerance": _MONEY}, "golden_sql": None},
        {"question": "按季度看", "expected": {"kind": "table", "oracle": "sales_east_quarter_table", "unit": "元"},
         "golden_sql": "SELECT CAST(EXTRACT(YEAR FROM 订单日期) AS INTEGER) AS 年份, "
         "'Q' || CAST(EXTRACT(QUARTER FROM 订单日期) AS VARCHAR) AS 季度, "
         f"ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE 区域 = '华东' "
         "GROUP BY 1, 2 ORDER BY 1, 2",
         "must_inherit": [{"type": "filter", "column": "区域", "value": "华东"},
                          {"type": "grain", "value": "quarter"}]},
    ]),
    _multi("mt_002", "sales", [
        {"question": "按月份统计 2025 年销售额", "expected": {"kind": "table", "oracle": "sales_month_2025", "unit": "元"}, "golden_sql": None},
        {"question": "只保留销售额最高的三个月", "expected": {"kind": "ranking", "oracle": "sales_top3_months_2025", "unit": "元"},
         "golden_sql": "SELECT STRFTIME(订单日期, '%Y-%m') AS 月份, ROUND(SUM(amt), 2) AS 销售额 FROM "
         f"(SELECT 订单日期, {AMT} AS amt FROM transactions WHERE {Y25}) s GROUP BY 1 "
         "ORDER BY 销售额 DESC LIMIT 3",
         "must_inherit": [{"type": "time_range", "value": "2025"},
                          {"type": "limit", "value": 3}]},
    ]),
    _multi("mt_003", "sales", [
        {"question": "按产品统计销售额", "expected": {"kind": "table", "oracle": "sales_product_sum", "unit": "元"},
         "golden_sql": f"SELECT 产品, ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions GROUP BY 产品 ORDER BY 销售额 DESC"},
        {"question": "换成折线图", "expected": {"kind": "chart_only", "must_mention": ["折线图"]},
         "golden_sql": None, "expected_sql_calls": 0},
    ]),
    _multi("mt_004", "sales", [
        {"question": "2025 年各区域销售额", "expected": {"kind": "table", "oracle": "sales_region_sum_2025", "unit": "元"},
         "golden_sql": None},
        {"question": "改成按季度对比 2025 与 2024 年", "expected": {"kind": "table", "oracle": "sales_quarter_region_2025_2024", "unit": "元"},
         "golden_sql": "SELECT CAST(EXTRACT(YEAR FROM 订单日期) AS INTEGER) AS 年份, "
         "'Q' || CAST(EXTRACT(QUARTER FROM 订单日期) AS VARCHAR) AS 季度, 区域, "
         f"ROUND(SUM({AMT}), 2) AS 销售额 FROM transactions WHERE "
         "订单日期 >= '2024-01-01' AND 订单日期 < '2026-01-01' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
         "must_inherit": [{"type": "grain", "value": "quarter"},
                          {"type": "time_range", "value": "2024"}]},
    ]),

    # ── unanswerable (5) ──
    _refusal("un_001", "unanswerable", "sales", "数据里的复购率是多少？", ["复购率"]),
    _refusal("un_002", "unanswerable", "sales", "客户的年龄分布如何？", ["年龄"]),
    _refusal("un_003", "unanswerable", "sales", "员工人数是多少？", ["员工"]),
    _refusal("un_004", "unanswerable", "sales", "退货率是多少？", ["退货率"]),
    _refusal("un_005", "unanswerable", "sales", "客户满意度评分是多少？", ["满意度"]),

    # ── non_sales (10) ──
    _scalar("ns_001", "non_sales", "students", "学生表一共有多少名学生？",
            "students_distinct_count",
            "SELECT COUNT(DISTINCT 学生) AS cnt FROM transactions", "名", {"abs": 0}),
    _scalar("ns_002", "non_sales", "students", "哪个班级平均分最高？",
            "students_top_class_avg",
            "SELECT 班级 FROM transactions WHERE 成绩 IS NOT NULL GROUP BY 班级 "
            "ORDER BY AVG(成绩) DESC LIMIT 1", "", {"abs": 0}),
    _scalar("ns_003", "non_sales", "students", "数学科目的平均分是多少？",
            "students_math_avg",
            "SELECT ROUND(AVG(成绩), 2) AS 平均分 FROM transactions WHERE 科目 = '数学'",
            "分", _SCORE),
    _scalar("ns_004", "non_sales", "students", "哪位学生的总分最高？",
            "students_top_student_total",
            "SELECT 学生 FROM transactions GROUP BY 学生 "
            "ORDER BY SUM(COALESCE(成绩, 0)) DESC LIMIT 1", "", {"abs": 0}),
    _scalar("ns_005", "non_sales", "hr", "哪个部门离职率最高？",
            "hr_top_dept_turnover",
            "SELECT 部门 FROM transactions GROUP BY 部门 ORDER BY AVG(是否离职) DESC LIMIT 1",
            "", {"abs": 0}),
    _scalar("ns_006", "non_sales", "hr", "公司整体离职率是多少？",
            "hr_overall_turnover",
            "SELECT ROUND(AVG(是否离职) * 100, 4) AS 离职率 FROM transactions", "%", _PCT),
    _scalar("ns_007", "non_sales", "hr", "研发部的平均月薪是多少元？",
            "hr_rd_avg_salary",
            "SELECT ROUND(AVG(月薪), 2) AS 平均月薪 FROM transactions WHERE 部门 = '研发部'",
            "元", _MONEY),
    _scalar("ns_008", "non_sales", "equipment", "设备表中一共有多少条记录？",
            "equip_row_count", "SELECT COUNT(*) AS cnt FROM transactions", "条", {"abs": 0}),
    _scalar("ns_009", "non_sales", "equipment", "设备的最高温度是多少摄氏度？",
            "equip_max_temp", "SELECT ROUND(MAX(温度), 2) AS 最高温度 FROM transactions",
            "℃", _SCORE),
    _scalar("ns_010", "non_sales", "equipment", "有多少条记录状态为告警？",
            "equip_alert_count",
            "SELECT COUNT(*) AS cnt FROM transactions WHERE 状态 = '告警'", "条", {"abs": 0}),
]

assert len(CASES) == 48, len(CASES)
CASE_BY_ID = {c["id"]: c for c in CASES}
DATASETS = ["sales", "students", "hr", "equipment"]


def dataset_path(dataset: str):
    from pathlib import Path
    return Path(__file__).resolve().parent / "fixtures" / f"{dataset}.csv"
