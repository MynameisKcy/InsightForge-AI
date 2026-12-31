"""
SQL Agent: 自然语言 → SQL → DataFrame
"""

import re
import time

import pandas as pd

from agents.analysis_facts import CONFLICT, verify_sql_with_spec
from agents.analysis_spec import AnalysisSpec, format_spec_directive
from agents.base import BaseAgent
from database.duckdb_manager import init_duckdb
from utils.cancel_token import get_cancel_token
from utils.logger_handler import logger
from utils.tracing import get_tracer, record_exception, traced

SQL_AGENT_SYSTEM_PROMPT = """你是一个专业的 SQL 生成助手。根据用户的数据分析需求和数据库 Schema，生成可执行的 DuckDB SQL 语句。

## 规则
1. **严格使用下面 Schema 中列出的列名和表名** —— 不要编造任何 Schema 中不存在的列名或表名。
2. 只输出 SQL 语句，放在 ```sql 代码块中。
3. SQL 必须完整、可直接执行，不要使用占位符。
4. 使用双引号引用列名（如果列名包含空格或特殊字符）。
5. 对于聚合查询，确保 GROUP BY 包含所有非聚合列。
6. 如果用户没有指定 LIMIT，默认添加 LIMIT 100。
7. 使用 DuckDB 兼容的 SQL 语法。
8. **只生成 SELECT 查询** —— 禁止生成 DROP/CREATE/INSERT/UPDATE/DELETE/ATTACH/ALTER/TRUNCATE 等任何写操作或 DDL 语句。

{primary_table_directive}

10. **列名已自动清洗**（HTML 实体/不可见字符/全角已归一），可直接使用 Schema 中的列名。若列名语义不明确，依据 Schema 提供的列统计（取值 values / nunique / min-max）推断该列含义（维度列还是度量列），**不要要求用户清洗或重传数据**。

## 数据库 Schema
{schema}

## 重要提示
- 仔细阅读上述 Schema 中的表名和列名。
- 只能使用 Schema 中实际存在的表名和列名来编写 SQL。
- 如果 Schema 中有 "Product Name" 列，请用双引号引用为 "Product Name"。
- 不要假设存在 Schema 中未出现的列名。
- 列名含义不清时，结合列取值与统计推断（取值为月份/年龄段/类别则是维度列，含 min-max 数值则是度量列）。

请根据用户需求生成 SQL："""


# 当 DataResolver 为主数据集限定了表名时，注入的硬指令（替换原"鼓励跨表 JOIN"规则 9）。
# Schema 文本经 get_enhanced_schema_text(tables=[primary]) 已只含该表，但仍用硬指令
# 防御 LLM 忽略 schema 自行脑补出其它表名。
_SCOPED_PRIMARY_TABLE_DIRECTIVE = """9. **目标数据集已限定为 `{primary_table}`**。所有 SQL 必须只查询该表（FROM/JOIN 中的表名只允许出现 `{primary_table}`）。禁止 JOIN 该用户账号下其它已注册的数据集表，即使它们在 Schema 之外存在——这会污染下游图表。"""

# 未限定主表时（backward compat：SQLAgent 单独使用，未经过 PlannerAgent 链），
# 保留旧的"支持跨表 JOIN"指令以不破坏既有行为。
_UNSCOPED_PRIMARY_TABLE_DIRECTIVE = """9. **跨表查询时请使用标准 SQL JOIN** —— 系统支持跨数据集关联分析。"""


class SQLAgent(BaseAgent):
    """自然语言转 SQL 并执行，返回 DataFrame。"""

    name = "sql_agent"

    def __init__(self, csv_path: str | None = None, user_id: str = "default", model=None):
        super().__init__(model=model)
        # 不在构造时绑定全局单例 db；改为按 user_id 获取独立实例，保证多用户隔离。
        # 保留 csv_path 参数仅为向后兼容；实际数据层隔离由 user_id 决定。
        self._default_user_id = user_id
        self.db = init_duckdb(csv_path, user_id=user_id)

    def run(self, input_data: dict) -> dict:
        """
        input_data = {
            "task": "查询2020年每个月的销售额",
            "table_name": "transactions",  # optional, default "transactions"
            "user_id": "u_alice_...",        # optional, 决定使用哪个用户的 DuckDB 实例
        }
        returns: {"sql": str, "dataframe_json": str, "row_count": int, "error": str | None}

        SQL 执行失败时，会把错误信息 + 原 SQL + 原 task 回灌 LLM 重新生成，
        最多重试 MAX_SQL_RETRIES 次（防止死循环）。
        """
        task = input_data.get("task", "")
        table_name = input_data.get("table_name", "transactions")
        # 主数据集表名（DataResolver 选出，PlannerAgent 下传）：用于 scoped schema
        # 暴露与 prompt 硬指令，防止 LLM 看到/写到同 user 其它数据集表。
        # 为空时退化为旧行为（暴露连接里所有表），保留 backward compat。
        primary_table = input_data.get("primary_table", "") or ""
        # 按 user_id 切换到该用户的独立 DuckDB 实例（多用户隔离）
        user_id = input_data.get("user_id") or self._default_user_id or "default"
        self.db = init_duckdb(user_id=user_id)

        if not task:
            return {"error": "No task provided", "dataframe_json": "[]", "row_count": 0,
                    "sql": "", "attempts": 0, "semantic_repairs": 0, "checks": [],
                    "budget_exhausted": False}

        # 已确认分析口径（可选）：语义校验 + 有限修复，与执行错误共用最多 3 次执行预算，
        # 其中语义修复最多 1 次。
        spec_data = input_data.get("analysis_spec")
        spec = AnalysisSpec.from_dict(spec_data) if isinstance(spec_data, dict) else spec_data
        task_for_sql = task + (format_spec_directive(spec) if isinstance(spec, AnalysisSpec) else "")

        # 生成 SQL
        tracer = get_tracer()
        with traced("sql.generate", attrs={"sql.task_length": len(task)}) as gen_span:
            sql = self._generate_sql(task_for_sql, table_name, primary_table=primary_table)
            gen_span.set_attribute("sql.has_joins", "JOIN" in sql.upper())
            gen_span.set_attribute("sql.length", len(sql))
        if not sql:
            return {"error": "Failed to generate SQL", "dataframe_json": "[]", "row_count": 0,
                    "sql": "", "attempts": 0, "semantic_repairs": 0, "checks": [],
                    "budget_exhausted": False}

        # 执行 SQL；执行错误与语义修复纳入同一生成查询预算（最多 3 次执行）
        max_executions = 3
        executions = 0
        semantic_repairs = 0
        budget_exhausted = False
        current_sql = sql
        last_error = None
        seen_signatures: set = set()
        last_checks: list = []
        last_semantic_checks: list = []
        deadline_at = input_data.get("deadline_monotonic")
        quota_check = input_data.get("quota_check")

        def _retry_allowed() -> bool:
            token = get_cancel_token()
            if token is not None and token.cancelled:
                return False
            if deadline_at is not None and time.monotonic() >= float(deadline_at):
                return False
            if callable(quota_check):
                try:
                    if not quota_check():
                        return False
                except Exception:
                    return False
            return True

        while executions < max_executions:
            if executions > 0 and not _retry_allowed():
                budget_exhausted = True
                break
            attempt = executions  # 0-based 执行序号
            executions += 1
            # start_span（非 current）：Span 内不产生子 Span，仅需挂到当前父 Span 之下
            exec_span = tracer.start_span("sql.execute")
            _exec_ts = time.perf_counter()
            try:
                exec_span.set_attribute("sql.attempt", attempt)
                df = self.db.query_df(current_sql)
                exec_span.set_attribute("sql.rows_returned", len(df))
                exec_span.set_attribute("status", "success")
                logger.info(f"SQLAgent executed query (attempt {attempt}), got {len(df)} rows")

                # 语义校验：受支持 SQL AST 与已确认口径逐项比对
                semantic_checks = []
                if isinstance(spec, AnalysisSpec):
                    cols = self._table_columns(primary_table, table_name)
                    semantic_checks = verify_sql_with_spec(
                        current_sql, spec, col_names=cols, attempt=semantic_repairs)
                last_semantic_checks = semantic_checks
                conflicts = [c for c in semantic_checks if c.status == CONFLICT]
                if conflicts and semantic_repairs < 1:
                    if executions >= max_executions or not _retry_allowed():
                        budget_exhausted = True
                    else:
                        semantic_repairs += 1
                        diff_text = "；".join(c.reason for c in conflicts)
                        fixed_sql = self._fix_sql(
                            current_sql, diff_text, task_for_sql, table_name,
                            primary_table=primary_table,
                            semantic_diff=[c.to_dict() for c in conflicts],
                        )
                        if fixed_sql and fixed_sql.strip() != current_sql.strip():
                            current_sql = fixed_sql
                            continue
                        budget_exhausted = True
                return {
                    "sql": current_sql,
                    "dataframe_json": df.to_json(orient="records", force_ascii=False),
                    "row_count": len(df),
                    "error": None,
                    "attempts": executions,
                    "semantic_repairs": semantic_repairs,
                    "checks": [c.to_dict() for c in semantic_checks],
                    "budget_exhausted": budget_exhausted,
                }
            except Exception as e:
                last_error = e
                record_exception(exec_span, e)
                logger.error("SQL 执行失败，第 %s 次尝试 (%s)", attempt, type(e).__name__)
                if executions >= max_executions:
                    break
                signature = (type(e).__name__, str(e), current_sql)
                if signature in seen_signatures:
                    break
                seen_signatures.add(signature)
                if not _retry_allowed():
                    budget_exhausted = True
                    break
                # 把错误信息回灌 LLM 重新生成 SQL
                fixed_sql = self._fix_sql(current_sql, str(e), task_for_sql, table_name,
                                          primary_table=primary_table)
                if not fixed_sql or fixed_sql.strip() == current_sql.strip():
                    # LLM 未产出新 SQL，放弃
                    break
                current_sql = fixed_sql
            finally:
                exec_span.set_attribute("duration_ms", round((time.perf_counter() - _exec_ts) * 1000, 1))
                exec_span.end()

        checks_out = [c.to_dict() for c in last_semantic_checks] if last_semantic_checks else last_checks
        return {
            "error": str(last_error) if last_error else "SQL retry budget exhausted",
            "dataframe_json": "[]", "row_count": 0, "sql": current_sql,
            "attempts": executions, "semantic_repairs": semantic_repairs,
            "checks": checks_out, "budget_exhausted": budget_exhausted,
        }

    def _table_columns(self, primary_table: str, table_name: str) -> list[str]:
        """取用于语义校验的列名（scoped 主表优先）。"""
        candidates = []
        for t in (primary_table, table_name):
            if t and t not in candidates:
                candidates.append(t)
        for t in candidates:
            try:
                from database.safety import safe_ident
                rows = self.db.execute_fetchall(f"DESCRIBE {safe_ident(t)}")
                if rows:
                    return [r[0] for r in rows]
            except Exception:
                continue
        try:
            return list(self.db.get_table_names())
        except Exception:
            return []

    def _generate_sql(self, task: str, table_name: str = "", fix_hint: dict | None = None,
                      primary_table: str = "") -> str:
        """使用 LLM 生成 SQL。若提供 fix_hint（上一轮错误信息），则要求 LLM 据此修正。

        primary_table：DataResolver 选出的主数据集表名。为空时退化为旧行为
        （暴露该连接所有表 + 旧的"支持跨表 JOIN"指令）。非空时只暴露该表
        到 schema 文本 + 注入"禁止跨表"硬指令，防 LLM 写出污染 SQL。
        """
        if primary_table:
            # 阶段 1.4 / 4.1:精简 schema 文本(列名 + 5 行 sample),替代全列统计
            # 大表 schema 从 5000-20000 字符降到 ~1000-3000 字符,prefill 省 5-10s
            schema_text = self.db.get_enhanced_schema_text(tables=[primary_table], compact=True)
            primary_table_directive = _SCOPED_PRIMARY_TABLE_DIRECTIVE.format(
                primary_table=primary_table
            )
        else:
            schema_text = self.db.get_enhanced_schema_text(compact=True)
            primary_table_directive = _UNSCOPED_PRIMARY_TABLE_DIRECTIVE
        prompt = SQL_AGENT_SYSTEM_PROMPT.format(
            schema=schema_text,
            primary_table_directive=primary_table_directive,
        )
        if fix_hint and fix_hint.get("semantic_diff"):
            diff_text = "\n".join(f"- {d.get('code')}: {d.get('reason')}"
                                  for d in fix_hint["semantic_diff"])
            user_content = (
                f"之前生成的 SQL 与已确认分析口径不一致，请按口径修正后重新生成 SQL。\n"
                f"用户需求：\n{task}\n\n"
                f"之前生成的 SQL：\n```sql\n{fix_hint['sql']}\n```\n\n"
                f"口径差异：\n{diff_text}\n\n"
                f"请修正上述差异（补齐筛选条件/日期期间/保留两期聚合值），只输出修正后的 SQL 代码块。"
            )
        elif fix_hint:
            user_content = (
                f"之前生成的 SQL 执行失败，请根据错误信息修正后重新生成 SQL。\n"
                f"用户需求：\n{task}\n\n"
                f"之前生成的 SQL：\n```sql\n{fix_hint['sql']}\n```\n\n"
                f"执行错误：\n{fix_hint['error']}\n\n"
                f"请修正上述错误，只输出修正后的 SQL 代码块。常见原因：列名错误（请严格用 Schema 中的列名）、"
                f"列名含空格需双引号、DuckDB 语法不兼容等。"
            )
        else:
            user_content = f"请为以下需求生成 SQL：\n{task}"
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_content},
        ]
        response = self._call_llm(messages)
        return self._extract_sql(response)

    def _extract_sql(self, text: str) -> str:
        """从 LLM 响应中提取 SQL 语句。"""
        # 尝试从代码块中提取
        match = re.search(r"```sql\s*([\s\S]*?)```", text)
        if match:
            return match.group(1).strip()
        # 尝试匹配 SELECT 开头的语句
        match = re.search(r"(SELECT[\s\S]*?);", text, re.IGNORECASE)
        if match:
            return match.group(1).strip() + ";"
        match = re.search(r"(SELECT[\s\S]*)", text, re.IGNORECASE)
        if match:
            sql = match.group(1).strip()
            if not sql.endswith(";"):
                sql += ";"
            return sql
        return text.strip()

    def _fix_sql(self, sql: str, error_msg: str, task: str, table_name: str,
                primary_table: str = "", semantic_diff: list[dict] | None = None) -> str:
        """把错误信息/口径差异 + 原 SQL + 原 task 回灌 LLM，重新生成修正后的 SQL。

        若 LLM 未产出新 SQL 或返回与原 SQL 相同，则返回空串表示放弃。
        primary_table 透传到 _generate_sql，确保重试用同一份 scoped schema/指令。
        """
        if not error_msg and not semantic_diff:
            return ""
        try:
            fixed = self._generate_sql(
                task, table_name,
                fix_hint={"sql": sql, "error": error_msg, "semantic_diff": semantic_diff or []},
                primary_table=primary_table,
            )
        except Exception as e:
            logger.error(f"_fix_sql LLM regeneration failed: {e}")
            return ""
        # 兜底：反引号→双引号（保留旧逻辑的快速修正能力）
        if fixed and "`" in fixed:
            fixed = fixed.replace("`", '"')
        if not fixed or fixed.strip() == sql.strip():
            logger.warning("_fix_sql: LLM 未产出有效的新 SQL")
            return ""
        return fixed

    def query_direct(self, sql: str) -> pd.DataFrame:
        """直接执行 SQL 查询（绕过 LLM），用于已知 SQL 的场景。"""
        return self.db.query_df(sql)
