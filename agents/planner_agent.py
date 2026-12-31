"""
Planner Agent: 任务规划与编排 —— 理解用户需求，拆解任务，调度 Agent 执行。
"""

import asyncio
import contextvars
import os
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FuturesTimeout

from agents.analysis_agent import AnalysisAgent
from agents.base import BaseAgent
from agents.export_agent import ExportAgent
from agents.pipeline_context import PipelineContext
from agents.report_agent import ReportAgent
from agents.schemas import PLAN_SCHEMA
from agents.sql_agent import SQLAgent
from agents.visualization_agent import VisualizationAgent
from agents.workflow import WorkflowRunner
from analysis.analysis_module import (
    ProductAnalysisAdapter,
    RiskAnalysisAdapter,
    TrendAnalysisAdapter,
)
from database.data_resolver import DataResolver
from memory.short_term import get_session
from memory.task_store import TaskRecord, get_task, new_task_id, save_task, update_progress
from utils.cancel_token import PipelineCancelledError, raise_if_cancelled
from utils.logger_handler import logger
from utils.progress_emitter import get_progress_emitter
from utils.request_context import reset_request_context, set_request_context
from utils.tracing import ATTR_STATUS, traced

# ── 阶段级容错（pipeline-fault-tolerance spec）──
# agent_name → PipelineContext 结果字段：失败时向该字段写降级占位 {"error":...}，
# 供 ReportAgent 渲染显式"本阶段不可用"而非静默缺数据。
_STAGE_RESULT_FIELD = {
    "sql_query": "sql_result",
    "trend_analysis": "trend_result",
    "product_analysis": "product_result",
    "risk_analysis": "risk_result",
    "visualization": "visualization_result",
    "report": "report_result",
    "export": "export_result",
}

# 阶段级超时默认值（config/agent.yml stage_timeout_seconds 缺失时回退）
_DEFAULT_STAGE_TIMEOUT = 120


def _stage_timeout_seconds() -> float:
    """读取阶段级超时（防御式：配置缺失/非法回退默认，<=0 禁用）。"""
    try:
        from utils.config_handler import agent_conf
        return float((agent_conf or {}).get("stage_timeout_seconds", _DEFAULT_STAGE_TIMEOUT))
    except Exception:
        return float(_DEFAULT_STAGE_TIMEOUT)


def _concurrency_mode() -> str:
    """独立分析并发模式：serial / 2way(两路试运行) / 3way(默认三路对照)。"""
    mode = os.getenv("ANALYSIS_CONCURRENCY_MODE", "3way").strip().lower()
    return mode if mode in ("serial", "2way", "3way") else "3way"


def _goal_evaluator_enabled() -> bool:
    """Goal 判断器开关（config/agent.yml goal_evaluator.enabled，缺省开）。
    关掉可省每次分析末尾的 1 次 LLM 调用。"""
    try:
        from utils.config_handler import agent_conf
        return bool((agent_conf or {}).get("goal_evaluator", {}).get("enabled", True))
    except Exception:
        return True


class RequestContext:
    """单次分析请求的上下文，按 user_id 隔离数据层，替代旧的实例属性。

    旧设计把 csv_path/dataset_name 存在 PlannerAgent 单例实例属性上，
    多用户并发会互相覆盖；改为每次请求构造局部 ctx 下传，天然隔离。
    """

    __slots__ = ("user_id", "session_id", "csv_path", "dataset_name",
                 "dataset_desc", "query", "primary_table", "workflow",
                 "base_version_id")

    def __init__(self, user_id: str = "default", session_id: str = "",
                 csv_path: str = "", dataset_name: str = "",
                 dataset_desc: str = "", query: str = "", primary_table: str = "",
                 base_version_id: str = ""):
        self.user_id = user_id or "default"
        self.session_id = session_id
        self.csv_path = csv_path
        self.dataset_name = dataset_name
        self.dataset_desc = dataset_desc
        self.query = query
        # DataResolver 选出的主数据集表名（与 dataset_name 同源：datasources_db
        # 中该数据集的 name 字段，等同 DuckDB 里的表名）。下传给 SQLAgent 让
        # get_enhanced_schema_text 只暴露该表，避免同 user 其它注册数据集
        # 出现在 LLM prompt 中导致意外 JOIN 污染输出。
        self.primary_table = primary_table
        # 请求级 WorkflowRunner（#3）：由 run()/run_stream() 在 pctx 创建后注入，
        # 三个 AnalysisAgent 共享同一 journal/stage_cache 引用；None = 未创建。
        self.workflow: WorkflowRunner | None = None
        # 跨轮复用基线版本（可选；仅授权版本内的结构化结果可复用）
        self.base_version_id = base_version_id


PLANNER_SYSTEM_PROMPT = """你是一个 AI 数据分析系统的任务规划器。根据用户的问题与数据特点，制定分析计划。

分析场景不限于销售/零售，也涵盖人口分布、交通流量、运营指标、财务等任意数据。请根据用户实际数据与问题选择合适的分析类型，不要默认套用"产品/销量/利润"等商业概念。

## 可用的分析能力
1. sql_query: 查询数据库获取数据（必须第一步）
2. trend_analysis: 趋势分析（数值随时间的变化趋势，增长率，异常时段）
3. product_analysis: 分组对比分析（按维度分组对比度量，TOP 项、分布占比、低表现项）
4. risk_analysis: 风险分析（度量异常检测、分组异常、低表现分组）
5. visualization: 生成图表（趋势图、柱状图、饼图、热力图、散点图）
6. report: 生成 Markdown 分析报告
7. export: 导出报告为 Word/PDF/HTML

## 规则
1. sql_query 必须是计划中的第一步，因为所有后续分析都依赖数据。
2. 根据用户问题与数据特点选择合适的分析类型，不必每类都加。
3. 趋势分析适合含时间列的数据；分组对比分析适合按类别维度对比度量。
4. 风险分析在用户提到"异常"、"风险"、"下降"、"问题"时加入。
5. 图表生成和报告生成通常放在最后。
6. 输出标准 JSON 格式的执行计划。

## 用户常见问题类型
- "销售额趋势" → sql + trend + visualization + report
- "各区人口分布" → sql + product + visualization + report
- "分析某指标下降原因" → sql + trend + product + risk + visualization + report
- "生成分析报告" → sql + trend + product + risk + visualization + report + export
- "各分组表现如何" → sql + product + risk + report

## 输出格式
{
  "plan": [
    {"step": 1, "agent": "sql_query", "task": "查询某某数据", "depends_on": []},
    {"step": 2, "agent": "trend_analysis", "task": "分析趋势", "depends_on": [1]},
    ...
  ],
  "reasoning": "为什么这样安排",
  "title": "报告标题建议"
}

只输出 JSON，不要有其他文本。
"""


AGENT_LABELS = {
    "sql_query": "SQL 查询",
    "trend_analysis": "趋势分析",
    "product_analysis": "分组对比分析",
    "risk_analysis": "风险分析",
    "visualization": "图表生成",
    "report": "生成报告",
    "export": "导出报告",
}


class PlannerAgent(BaseAgent):
    """任务规划与编排 Agent：整个系统的入口和协调器。"""

    name = "planner_agent"

    @staticmethod
    def _sanitize_plan(plan: list[dict]) -> list[dict]:
        """LLM 计划的后校验闸：去重/上限/重编号 + depends_on 重映射。

        弱模型会吐出 product_analysis×4、visualization×3 式重复计划（live 实锤），
        原样执行既拖长链路又让前端步骤清单重复。规则：
        - 非可视化 agent 全局唯一（保留首个），visualization 上限 3；
        - report 步强制保留（分析链的终点不能被截断丢掉）；
        - 总步数上限 10，超出时丢弃最早的非 report 步骤；
        - step 重编号为 1..N 连续；depends_on 经旧→新映射重建，
          被删步骤的依赖回指其保留首例，悬空依赖剔除。
        """
        viz_cap, max_steps = 3, 10
        first_by_agent: dict[str, int] = {}   # agent → 其保留首例(旧 step 号)
        alias: dict[int, int] = {}            # 被删旧号 → 保留代表旧号
        selected: list[dict] = []
        viz_count, last_viz_old = 0, None
        for s in plan:
            old = s.get("step")
            agent = s.get("agent", "")
            if agent == "visualization":
                if viz_count >= viz_cap:
                    alias[old] = last_viz_old
                    continue
                viz_count += 1
                last_viz_old = old
            elif agent in first_by_agent:
                alias[old] = first_by_agent[agent]
                continue
            else:
                first_by_agent[agent] = old
            selected.append(s)
        # 强制保留 report（取最后一个被截掉的 report 一并入选）
        reports_kept = [s for s in selected if s.get("agent") == "report"]
        reports_dropped = [s for s in plan[len(selected):]
                           if s.get("agent") == "report" and s.get("step") not in alias]
        if not reports_kept and reports_dropped:
            dropped_last = reports_dropped[-1]
            selected.append(dropped_last)
        elif len(reports_kept) > 1:
            for extra in reports_kept[1:]:
                alias[extra["step"]] = reports_kept[0]["step"]
                selected.remove(extra)
        while len(selected) > max_steps:
            for i, s in enumerate(selected):
                if s.get("agent") != "report":
                    del selected[i]
                    break
        resolve = {s["step"]: i + 1 for i, s in enumerate(selected)}
        out = []
        for i, s in enumerate(selected):
            new_deps = set()
            for d in s.get("depends_on", []):
                target = resolve.get(d, resolve.get(alias.get(d)))
                if target is not None:
                    new_deps.add(target)
            out.append(dict(s, step=i + 1,
                            depends_on=sorted(new_deps - {i + 1})))
        return out

    def __init__(self, user_id=None):
        super().__init__(user_id)   # self.model = 该用户的 LLM（按 user_id 缓存）
        _model = self.model  # 本用户的 LLM；构造期注入每个子 Agent，实现整条流水线 user_id 隔离
        self.sql_agent = SQLAgent(model=_model)
        self.trend_agent = AnalysisAgent(TrendAnalysisAdapter(), model=_model)
        self.product_agent = AnalysisAgent(ProductAnalysisAdapter(), model=_model)
        self.risk_agent = AnalysisAgent(RiskAnalysisAdapter(), model=_model)
        self.viz_agent = VisualizationAgent(model=_model)
        self.report_agent = ReportAgent(model=_model)
        self.export_agent = ExportAgent(model=_model)
        # 不再保存请求级状态（_current_csv_path/_current_dataset_name/_last_loaded_csv），
        # 改为每次请求用 RequestContext 局部变量下传，避免多用户并发竞态。

        self._agent_map = {
            "sql_query": self._run_sql,
            "trend_analysis": self._run_trend,
            "product_analysis": self._run_product,
            "risk_analysis": self._run_risk,
            "visualization": self._run_visualization,
            "report": self._run_report,
            "export": self._run_export,
        }

    def _resolve_context(self, input_data: dict) -> RequestContext:
        """从 input_data 解析 user_id/session_id，并探测数据集，构造请求上下文。

        DuckDB 实例按 user_id 隔离：init_duckdb(user_id, csv_path) 内部会缓存实例，
        并在需要切换 CSV 时 reload（每个实例独立 :memory: 连接，无跨用户竞态）。
        """
        user_id = input_data.get("user_id") or "default"
        session_id = input_data.get("session_id", "")

        try:
            resolved = DataResolver.resolve(input_data.get("query", ""), user_id=user_id)
            csv_path = resolved.get("csv_path", "")
            dataset_name = resolved.get("name", "Unknown Dataset")
            dataset_desc = resolved.get("description", "")
            # 主数据集真实 DuckDB 表名由 DataResolver 单独返回（primary_table），与
            # 可读名 name/display_name 分离：静态内置数据集 name 是 display 名（如
            # "Superstore Sales Dataset"），真实表名恒为 transactions，拿 name 当表名
            # 下传会撞 validate_table_name SecurityError（8-28 报告 §2 P0-A）。下传给
            # SQLAgent 用于 scoped schema，避免同 user 其它数据集被意外注入 LLM prompt。
            primary_table = resolved.get("primary_table", "")
        except Exception as e:
            logger.warning(f"DataResolver failed: {e}, using default dataset")
            csv_path = ""
            dataset_name = "Online Shopping Dataset"
            dataset_desc = ""
            primary_table = ""

        ctx = RequestContext(user_id=user_id, session_id=session_id,
                             csv_path=csv_path, dataset_name=dataset_name,
                             dataset_desc=dataset_desc, query=input_data.get("query", ""),
                             primary_table=primary_table,
                             base_version_id=input_data.get("base_version_id", "") or "")

        # 确保该 user 的 DuckDB 实例加载了本次所需 CSV（实例内部按 last_loaded_csv 判重）
        if csv_path and os.path.exists(csv_path):
            from database.duckdb_manager import init_duckdb
            init_duckdb(csv_path=csv_path, user_id=user_id)

        return ctx

    @staticmethod
    def _init_run_metrics(pctx: PipelineContext) -> None:
        pctx.run_metrics = {
            "_perf_start": time.perf_counter(),
            "queue_ms": 0.0,
            "first_content_ms": None,
            "steps": [],
            "sql_attempts": 0,
            "semantic_repairs": 0,
            "recompute_queries": 0,
            "duplicate_calls": 0,
            "concurrency_mode": _concurrency_mode(),
            "concurrency_groups": [],
            "reused_structured_result": False,
        }

    @staticmethod
    def _finalize_run_metrics(pctx: PipelineContext) -> dict:
        cache_hits = sum(1 for e in (pctx.journal or [])
                         if isinstance(e, dict) and e.get("status") == "cache_hit")
        public = {k: v for k, v in pctx.run_metrics.items() if not str(k).startswith("_")}
        public["duplicate_calls"] = int(public.get("duplicate_calls", 0)) + cache_hits
        public.setdefault("queue_ms", 0.0)
        return public

    @staticmethod
    def _emit_progress(event_type: str, data: dict | None = None) -> None:
        """向当前请求的进度通道发射事件（无通道时 no-op，如同步 /api/analysis 路径）。"""
        try:
            emitter = get_progress_emitter()
            if emitter is not None:
                emitter.emit(event_type, data)
        except Exception:
            pass

    def run(self, input_data: dict) -> dict:
        """
        input_data = {
            "query": "用户自然语言问题",
            "history": [{"role": "user"|"assistant", "content": str}] (optional),
            "user_id": "u_...",      # optional, 决定数据层隔离
            "session_id": "...",     # optional
        }
        returns: 完整分析结果，包含 report 和 export 信息
        """
        query = input_data.get("query", "")
        history = input_data.get("history", [])
        if not query:
            return {"error": "No query provided"}

        # 0. 解析请求上下文（按 user_id 隔离数据集，替代旧的实例属性）
        ctx = self._resolve_context(input_data)

        # 0.5 查询改写：结合近期对话历史消解指代，使多轮 query（如"分析它的趋势"）
        # 以自包含形式进入规划。改写仅用于规划；原始 query 仍作为对外的标题/标签。
        # 详见 docs/adr/0002-query-rewriting-two-points.md
        plan_query = self._rewrite_query(query, ctx.user_id, ctx.session_id)

        with traced("planner.plan",
                    attrs={"planner.query_length": len(plan_query)}) as plan_span:
            plan_data = self._create_plan(plan_query, history)
            plan = plan_data.get("plan", [])
            title = plan_data.get("title", "数据分析报告")
            reasoning = plan_data.get("reasoning", "")
            plan_span.set_attribute("planner.step_count", len(plan))

        if not plan:
            # 如果 LLM 规划失败，使用默认计划
            plan = self._default_plan(query)
            title = "数据分析报告"

        # step 缺省守卫：弱模型可能漏掉 step 字段（schema 允许缺省），
        # _sanitize_plan 依赖 step 做去重/重映射，缺失会导致 KeyError；
        # 这里按顺序补号，再交给 sanitize 语义后校验。
        for i, s in enumerate(plan):
            if not isinstance(s.get("step"), int):
                s["step"] = i + 1

        # 计划后校验闸：去重/上限/重编号（弱模型重复步骤免疫，见 _sanitize_plan）
        plan = self._sanitize_plan(plan)

        logger.info(f"Planner created plan with {len(plan)} steps: {[s['agent'] for s in plan]}")

        # 进度：把完整计划下发给前端，供步骤清单渲染（无 emitter 时 no-op）；
        # 附带规划理由（reasoning）——前端在步骤清单上方渲染"为什么这么拆"
        try:
            from utils.decision_log import log_decision, make_decision
            log_decision(make_decision(
                source="planner", reasoning=reasoning[:500],
                tool_selected="planner.plan",
                tool_args={"step_count": len(plan), "steps": [s.get("agent", "") for s in plan]},
            ))
        except Exception:
            pass
        self._emit_progress("plan", {
            "title": title,
            "reasoning": reasoning[:500],
            "steps": [
                {
                    "step": s.get("step"),
                    "agent": s.get("agent", ""),
                    "label": AGENT_LABELS.get(s.get("agent", ""), s.get("agent", "")),
                    "task": s.get("task", query),
                }
                for s in plan
            ],
        })

        # 2. 按计划执行
        pctx = PipelineContext(title=title)
        self._init_run_metrics(pctx)
        # 请求级 WorkflowRunner：三个 AnalysisAgent 共享 journal/stage_cache（#3）
        ctx.workflow = WorkflowRunner(pctx.journal, pctx.stage_cache)

        # ── Task System（#1）：计划持久化。失败仅告警不阻断流水线（best-effort）──
        rec = None
        try:
            rec = save_task(TaskRecord(
                id=new_task_id(), owner=ctx.user_id, session_id=ctx.session_id,
                query=query, title=title, plan=plan,
                dataset_name=ctx.dataset_name, primary_table=ctx.primary_table,
                status="running",
            ))
        except Exception as e:
            logger.warning(f"Task record create failed (user={ctx.user_id}): {e}")

        # 阶段 1.5 / 2.1:识别 trend+product+risk 三并发组(depends_on 完全相同的
        # 三个 AnalysisAgent)。预扫描一次性识别,for 循环里遇组头时改 gather。
        parallel_group = self._detect_analysis_concurrency_group(plan)
        pctx.run_metrics["_plan_ready_perf"] = time.perf_counter()

        try:
            for step in plan:
                # 客户端断连取消：步骤边界检查（长流水线尽早止损；单步内不抢占）
                try:
                    raise_if_cancelled()
                except PipelineCancelledError:
                    self._emit_progress("cancelled", {"step": step.get("step", 0)})
                    logger.info(f"Pipeline cancelled by client disconnect at step "
                                f"{step.get('step', 0)} ({step.get('agent', '')})")
                    raise

                agent_name = step.get("agent", "")
                step_num = step.get("step", 0)

                # 检查依赖是否完成（失败步骤不进 completed_steps，其依赖者自动跳过）
                if not self._deps_ready(step, pctx):
                    logger.warning(f"Step {step_num} depends on {step.get('depends_on', [])} "
                                   f"which is not ready, skipping")
                    continue

                # 阶段 1.5 / 2.1:并发组处理。组头触发 gather(把 trend/product/risk
                # 三个 step 用 asyncio.gather 跑在 _execute_step_async),其余两个
                # 成员 step 跳过(已包含在 gather 中)。无并发组时 fall through 到
                # 串行路径,行为完全不变。
                if parallel_group and step_num == parallel_group["head_step_num"]:
                    self._execute_analysis_group_concurrent(parallel_group, pctx, ctx, query)
                    if rec is not None:
                        self._persist_task_step(
                            ctx.user_id, rec.id, pctx,
                            [s.get("agent", "") for s in parallel_group["steps"]])
                    continue
                if parallel_group and step_num in parallel_group["member_step_nums"]:
                    # 成员 step 已被并发组处理,跳过(避免重复执行)
                    continue

                self._emit_progress("step_start", {"step": step_num})

                # 每步一个 planner.step span（观测）包住 _execute_step（阶段级容错）；
                # _execute_step 吞异常降级、只回状态，故 mark_success=False、span 状态由返回值呈现
                status = "failed"
                with traced("planner.step",
                            attrs={"planner.step_index": step_num,
                                   "planner.agent_name": agent_name},
                            mark_success=False) as step_span:
                    status = self._execute_step(step, pctx, ctx)
                    step_span.set_attribute(ATTR_STATUS, "success" if status == "ok" else "error")
                # 仅成功才标记完成（_execute_step 内部已 add completed_steps）；
                # 失败标记 error，避免 UI 把失败步骤误显示为 ✓
                if status == "ok":
                    self._emit_progress("step_done", {"step": step_num})
                    # Task System：逐步持久化进度（sql 步顺带存 dataframe_json 快照）
                    if rec is not None:
                        self._persist_task_step(
                            ctx.user_id, rec.id, pctx, [agent_name],
                            dataframe_json=pctx.dataframe_json if agent_name == "sql_query" else None)
                else:
                    self._emit_progress("step_error", {"step": step_num})
        except PipelineCancelledError:
            if rec is not None:
                try:
                    update_progress(ctx.user_id, rec.id,
                                    completed_steps=sorted(pctx.completed_steps),
                                    status="cancelled")
                except Exception as e:
                    logger.warning(f"Task cancel persist failed: {e}")
            raise

        # 3. 汇总结果（终态持久化：completed / failed）
        if rec is not None:
            try:
                update_progress(ctx.user_id, rec.id,
                                completed_steps=sorted(pctx.completed_steps),
                                status="completed" if pctx.success else "failed")
            except Exception as e:
                logger.warning(f"Task final persist failed: {e}")

        # ── Goal 判断（#2）：plan 完成 ≠ 目标达成。失败路径直接按 errors 出
        #    确定性结论（不烧 LLM）；成功路径做独立 LLM 评估；评估器故障 fail-open ──
        goal_check = None
        if _goal_evaluator_enabled():
            if not pctx.success:
                goal_check = {
                    "goal_met": False,
                    "gap": "分析过程中存在阶段错误，目标未完整达成",
                    "suggested_followup": "请修正上述问题后重新发起分析",
                    "errors": list(pctx.errors)[:5],
                }
            else:
                try:
                    from agents.goal_evaluator import GoalEvaluator
                    digest = {
                        "title": pctx.title,
                        "errors": list(pctx.errors)[:10],
                        "stage_statuses": [
                            {"label": e.get("label"), "status": e.get("status")}
                            for e in (pctx.journal or [])][-20:],
                        "report_head": (pctx.report_markdown or "")[:1200],
                    }
                    goal_check = GoalEvaluator(user_id=ctx.user_id).evaluate(query, digest)
                except Exception as e:
                    logger.warning(f"Goal evaluation failed: {e}")
                    goal_check = {
                        "goal_met": True, "gap": "", "suggested_followup": "",
                        "note": "goal evaluator unavailable",
                    }

        return {
            "query": query,
            "title": pctx.title,
            "reasoning": reasoning,
            "plan": plan,
            "results": pctx,
            "errors": pctx.errors,
            "report": pctx.report_result or {},
            "exports": pctx.export_result or {},
            "dataset": {
                "name": ctx.dataset_name,
                "csv_path": ctx.csv_path,
            },
            "success": pctx.success,
            "task_id": rec.id if rec is not None else None,
            "goal_check": goal_check,
            # 事实与校验（B1/B2）：服务端渲染摘要与自由文本分开展示
            "analysis_spec": pctx.analysis_spec,
            "facts": pctx.facts,
            "checks": pctx.checks,
            "fact_summary": pctx.fact_summary,
            "fact_published": pctx.fact_published,
            "clarification": pctx.clarification,
            "run_metrics": self._finalize_run_metrics(pctx),
        }

    def _format_history(self, history: list[dict]) -> str:
        """将历史对话格式化为文本。"""
        if not history:
            return ""
        lines = []
        for h in history[-20:]:  # 最多保留最近 20 条
            role = "用户" if h.get("role") == "user" else "助手"
            content = str(h.get("content", ""))[:300]
            lines.append(f"{role}: {content}")
        return "\n".join(lines)

    def _rewrite_query(self, query: str, user_id: str, session_id: str = "") -> str:
        """结合近期对话历史把 query 改写为自包含形式（消解指代）。

        失败时回退原始 query。改写结果仅用于规划，不替换对外 query（标题/标签仍用原文）。
        多用户/多会话隔离：历史按 session_id 取（get_session），ctx.session_id 优先、
        缺失则退回 contextvar current_session_id。改写器模型按 user_id 取。
        详见 docs/adr/0002-query-rewriting-two-points.md
        """
        from agents.query_rewriter import QueryRewriter
        try:
            from utils.request_context import get_session_id as _get_ctx_session_id
            sid = session_id or _get_ctx_session_id()
            history = get_session(sid, user_id).get_context(max_turns=6)
            return QueryRewriter(user_id).rewrite(query, history)
        except Exception as e:
            logger.warning("Query rewrite failed, using original query: %s", e)
            return query

    def run_stream(self, input_data: dict):
        """
        流式执行版本：yield (event_type, data) 元组，支持前端实时展示进度。

        event_type:
          - "status": 状态消息，data 为 str
          - "step_start": 步骤开始，data 为 {"step": int, "agent": str, "task": str}
          - "step_done": 步骤完成，data 为 {"step": int, "agent": str}
          - "report": 报告 markdown 内容，data 为 str
          - "charts": 图表列表，data 为 list
          - "exports": 导出文件列表，data 为 list
          - "done": 全部完成，data 为完整结果 dict
          - "error": 错误消息，data 为 str
        """
        query = input_data.get("query", "")
        if not query:
            yield ("error", "No query provided")
            return

        # 0. 解析请求上下文（按 user_id 隔离数据集）
        ctx = self._resolve_context(input_data)

        # 1. 生成计划
        yield ("status", "正在分析您的问题，制定分析计划...")
        history = input_data.get("history", [])
        plan_data = self._create_plan(query, history)
        plan = plan_data.get("plan", [])
        title = plan_data.get("title", "数据分析报告")

        if not plan:
            plan = self._default_plan(query)
            title = "数据分析报告"

        # step 缺省守卫（与 run() 同）：补号后再 sanitize
        for i, s in enumerate(plan):
            if not isinstance(s.get("step"), int):
                s["step"] = i + 1
        plan = self._sanitize_plan(plan)

        logger.info(f"Planner created plan with {len(plan)} steps: {[s['agent'] for s in plan]}")

        # 2. 按计划逐步执行
        pctx = PipelineContext(title=title)
        self._init_run_metrics(pctx)
        ctx.workflow = WorkflowRunner(pctx.journal, pctx.stage_cache)
        parallel_group = self._detect_analysis_concurrency_group(plan)
        pctx.run_metrics["_plan_ready_perf"] = time.perf_counter()

        for step in plan:
            # 客户端断连取消：步骤边界检查（与 run() 一致）
            raise_if_cancelled()

            agent_name = step.get("agent", "")
            task = step.get("task", query)

            step_num = step.get("step", 0)

            # 检查依赖
            if not self._deps_ready(step, pctx):
                logger.warning(f"Step {step_num} depends on {step.get('depends_on', [])} "
                               f"which is not ready, skipping")
                continue

            # 并发组（与 run 共用同一执行逻辑）
            if parallel_group and step_num == parallel_group["head_step_num"]:
                for s in parallel_group["steps"]:
                    yield ("step_start", {"step": s["step"], "agent": s.get("agent", ""),
                                          "task": s.get("task", query)})
                self._execute_analysis_group_concurrent(parallel_group, pctx, ctx, query)
                yield ("status", "并发分析完成")
                continue
            if parallel_group and step_num in parallel_group["member_step_nums"]:
                continue

            yield ("step_start", {"step": step_num, "agent": agent_name, "task": task})
            yield ("status", f"步骤 {step_num}: {task}...")

            status = self._execute_step(step, pctx, ctx)
            # 修复：失败步骤 yield step_error（非 step_done），与 run() 一致，
            # 避免前端把失败步骤误显示为 ✓
            if status == "ok":
                yield ("step_done", {"step": step_num, "agent": agent_name})
            else:
                yield ("step_error", {"step": step_num, "agent": agent_name})

        # 3. 输出图表
        if pctx.charts:
            yield ("charts", pctx.charts)

        # 4. 输出导出文件
        if pctx.export_files:
            yield ("exports", pctx.export_files)

        # 5. 输出最终报告
        if pctx.report_markdown:
            yield ("report", pctx.report_markdown)

        # 6. 完成
        final_result = {
            "query": query,
            "title": pctx.title,
            "plan": plan,
            "results": pctx,
            "errors": pctx.errors,
            "report": pctx.report_result or {},
            "exports": pctx.export_result or {},
            "dataset": {
                "name": ctx.dataset_name,
                "csv_path": ctx.csv_path,
            },
            "success": pctx.success,
            "analysis_spec": pctx.analysis_spec,
            "facts": pctx.facts,
            "checks": pctx.checks,
            "fact_summary": pctx.fact_summary,
            "fact_published": pctx.fact_published,
            "clarification": pctx.clarification,
            "run_metrics": self._finalize_run_metrics(pctx),
        }
        yield ("done", final_result)

    # ── Agent 执行方法 ──

    @staticmethod
    def _deps_ready(step: dict, pctx: PipelineContext) -> bool:
        """步骤的 depends_on 是否全部已完成。"""
        return all(d in pctx.completed_steps for d in step.get("depends_on", []))

    def _execute_step(self, step: dict, pctx: PipelineContext,
                      ctx: "RequestContext") -> str:
        """执行单步（依赖已由调用方检查）：阶段级超时 + try/except + 降级占位。

        返回 "ok" | "failed"。进度发射（step_done/step_error）由调用方按路径
        各自处理，本方法只返回状态。沿用 #4 SSE 取消的"不抢占 LLM"约束：
        超时仅放弃线程（残留完成、结果丢弃），不中断进行中的 LLM 调用。

        阶段级 timing：入口/出口 perf_counter，无论成功失败都 emit step_timing
        + 落 OTel span.stage.duration_ms 属性。前端 STEP_TIMING 帧按 step
        追加"X秒"，用于 per-step 计时展示 + 阶段 1 优化 ROI 测量。
        """
        agent_name = step.get("agent", "")
        task = step.get("task", "")
        step_num = step.get("step", 0)
        handler = self._agent_map.get(agent_name)
        if handler is None:
            pctx.errors.append(f"Unknown agent: {agent_name}")
            self._write_degradation(pctx, agent_name, f"未知 agent: {agent_name}")
            return "failed"

        # 阶段级 timing：起点 perf_counter
        stage_start = time.perf_counter()
        stage_status = "ok"
        timeout = _stage_timeout_seconds()
        token = set_request_context(ctx.user_id, ctx.session_id)
        try:
            if timeout and timeout > 0:
                # 每步独立单线程池（串行执行，池仅用于超时控制）；with 会 wait=True
                # 阻塞至残留线程完成——违背放弃语义，故手动 shutdown(wait=False)。
                ex = ThreadPoolExecutor(max_workers=1)
                fut = ex.submit(contextvars.copy_context().run, handler, task, pctx, ctx)
                try:
                    fut.result(timeout=timeout)
                except _FuturesTimeout:
                    ex.shutdown(wait=False)
                    logger.warning(f"Step {step_num} ({agent_name}) timed out after {timeout}s")
                    # 弃用标记：被放弃线程仍会跑完，落库方据此跳过持久化（孤儿图表治理）
                    pctx.abandoned_agents.add(agent_name)
                    pctx.errors.append(f"Step {step_num} ({agent_name}) timeout after {timeout}s")
                    self._write_degradation(pctx, agent_name, f"超时（{timeout}s）")
                    stage_status = "failed"
                    return "failed"
                ex.shutdown(wait=False)
            else:
                handler(task, pctx, ctx)
            pctx.completed_steps.add(step_num)
            return "ok"
        except Exception as e:
            logger.error(f"Step {step_num} ({agent_name}) failed: {e}")
            logger.error(traceback.format_exc())
            pctx.errors.append(f"Step {step_num} ({agent_name}) failed: {e}")
            self._write_degradation(pctx, agent_name, str(e))
            stage_status = "failed"
            return "failed"
        finally:
            reset_request_context(token)
            # 无论成功失败都报告时长(失败也占用 wall-clock,优化 ROI 需看见)
            stage_duration_ms = round((time.perf_counter() - stage_start) * 1000, 1)
            plan_perf = pctx.run_metrics.get(
                "_plan_ready_perf", pctx.run_metrics.get("_perf_start", stage_start))
            queue_ms = round(max(0.0, stage_start - plan_perf) * 1000, 1)
            pctx.run_metrics.setdefault("steps", []).append({
                "step": step_num, "agent": agent_name,
                "queue_ms": queue_ms, "duration_ms": stage_duration_ms,
                "status": stage_status,
            })
            if stage_status == "ok" and pctx.run_metrics.get("first_content_ms") is None:
                perf_start = pctx.run_metrics.get("_perf_start", stage_start)
                pctx.run_metrics["first_content_ms"] = round(
                    (time.perf_counter() - perf_start) * 1000, 1)
            self._emit_progress("step_timing", {
                "step": step_num,
                "agent": agent_name,
                "duration_ms": stage_duration_ms,
                "status": stage_status,
                "queue_ms": queue_ms,
                "sql_attempts": pctx.run_metrics.get("sql_attempts", 0),
                "recompute_queries": pctx.run_metrics.get("recompute_queries", 0),
            })

    async def _execute_step_async(self, step: dict, pctx: PipelineContext,
                                  ctx: "RequestContext") -> str:
        """异步版 _execute_step:用 asyncio.to_thread 把同步 handler 跑在 default
        executor,await 释放 event loop。是 2.1(Trend/Product/Risk 三并发)的硬前置。

        与 _execute_step 的区别:handler 在子线程跑,await 让出 event loop,
        上层 (run_async) 可在此期间调度其他 step 的 gather,实现真并发。
        业务逻辑、emit、timing、错误处理均沿用 _execute_step 不变(委派)。

        不动 BaseAgent(仍走 _call_llm 同步路径);本方法只是把"调用方"
        从同步 thread 切换到 default executor。LangChain 内部 ainvoke 也是
        走 to_thread(self.invoke),效果等价。
        """
        agent_name = step.get("agent", "")
        task = step.get("task", "")
        step_num = step.get("step", 0)
        handler = self._agent_map.get(agent_name)
        if handler is None:
            pctx.errors.append(f"Unknown agent: {agent_name}")
            self._write_degradation(pctx, agent_name, f"未知 agent: {agent_name}")
            return "failed"

        # 阶段级 timing:与同步版同口径(perf_counter 起点),失败 finally 也报。
        stage_start = time.perf_counter()
        stage_status = "ok"
        timeout = _stage_timeout_seconds()
        token = set_request_context(ctx.user_id, ctx.session_id)
        try:
            if timeout and timeout > 0:
                # asyncio.wait_for 包装 to_thread,与原 ThreadPoolExecutor 语义对齐:
                # 超时取消 task(handler 仍在子线程跑至完成),不抢占 LLM。
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(handler, task, pctx, ctx),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    logger.warning(f"Step {step_num} ({agent_name}) timed out after {timeout}s")
                    # 弃用标记：被放弃线程仍会跑完，落库方据此跳过持久化（孤儿图表治理）
                    pctx.abandoned_agents.add(agent_name)
                    pctx.errors.append(f"Step {step_num} ({agent_name}) timeout after {timeout}s")
                    self._write_degradation(pctx, agent_name, f"超时（{timeout}s）")
                    stage_status = "failed"
                    return "failed"
            else:
                await asyncio.to_thread(handler, task, pctx, ctx)
            pctx.completed_steps.add(step_num)
            return "ok"
        except Exception as e:
            logger.error(f"Step {step_num} ({agent_name}) failed: {e}")
            logger.error(traceback.format_exc())
            pctx.errors.append(f"Step {step_num} ({agent_name}) failed: {e}")
            self._write_degradation(pctx, agent_name, str(e))
            stage_status = "failed"
            return "failed"
        finally:
            reset_request_context(token)
            # 与同步版完全一致的 step_timing 事件,前端契约不破。
            stage_duration_ms = round((time.perf_counter() - stage_start) * 1000, 1)
            self._emit_progress("step_timing", {
                "step": step_num,
                "agent": agent_name,
                "duration_ms": stage_duration_ms,
                "status": stage_status,
            })

    @staticmethod
    def _detect_analysis_concurrency_group(plan: list[dict], mode: str | None = None) -> dict | None:
        """识别可并发的独立分析组（返回 None = 串行）。

        - 3way（默认对照）：trend/product/risk 三件套 depends_on 完全相同；
        - 2way（试运行）：同一依赖下已就绪的任意两个独立分析模块；
        - serial：不并发。
        不改 plan 本身：组内成员 step 由组头统一执行并合并，其余步骤照常串行。
        """
        mode = (mode if mode is not None else _concurrency_mode()).strip().lower()
        if mode not in ("2way", "3way") or not plan:
            return None
        analysis_agents = {"trend_analysis", "product_analysis", "risk_analysis"}
        selected = [s for s in plan
                    if s.get("agent") in analysis_agents and isinstance(s.get("step"), int)]
        if len(selected) < (3 if mode == "3way" else 2):
            return None
        required = 3 if mode == "3way" else 2
        groups: dict[tuple, list[dict]] = {}
        for s in sorted(selected, key=lambda x: x["step"]):
            key = tuple(sorted(s.get("depends_on", [])))
            groups.setdefault(key, []).append(s)
        chosen = None
        for steps in groups.values():
            if len(steps) >= required:
                chosen = steps[:required]
                break
        if chosen is None:
            return None
        if mode == "3way" and {s.get("agent") for s in chosen} != analysis_agents:
            return None
        head = chosen[0]["step"]
        return {
            "head_step_num": head,
            "member_step_nums": [s["step"] for s in chosen[1:]],
            "steps": chosen,
            "mode": mode,
            "concurrency": len(chosen),
        }

    @staticmethod
    def _make_worker_context(pctx: "PipelineContext") -> "PipelineContext":
        """工作线程只读输入：复制必要输入字段到独立上下文，不直接写主线程 pctx。"""
        wctx = PipelineContext(title=pctx.title)
        wctx.dataframe_json = pctx.dataframe_json
        wctx.sql_result = pctx.sql_result
        wctx.stage_cache = pctx.stage_cache
        wctx.journal = pctx.journal
        wctx.analysis_spec = pctx.analysis_spec
        return wctx

    @staticmethod
    def _copy_request_context(ctx: "RequestContext") -> "RequestContext":
        c = RequestContext(user_id=ctx.user_id, session_id=ctx.session_id,
                           csv_path=ctx.csv_path, dataset_name=ctx.dataset_name,
                           dataset_desc=ctx.dataset_desc, query=ctx.query,
                           primary_table=ctx.primary_table)
        c.workflow = ctx.workflow
        return c

    def _run_group_branch(self, step: dict, pctx: "PipelineContext",
                          ctx: "RequestContext", submit_ts: float) -> dict:
        """工作线程入口：只读输入 → 返回独立结果（由主线程按步骤编号合并）。"""
        agent_name = step.get("agent", "")
        task = step.get("task", "")
        started_at = time.perf_counter()
        queue_ms = round(max(0.0, started_at - submit_ts) * 1000, 1)
        token = set_request_context(ctx.user_id, ctx.session_id)
        try:
            handler = self._agent_map.get(agent_name)
            if handler is None:
                return {"status": "failed", "error": f"未知 agent: {agent_name}",
                        "queue_ms": queue_ms, "duration_ms": 0.0}
            wctx = self._make_worker_context(pctx)
            wctx_ctx = self._copy_request_context(ctx)
            handler(task, wctx, wctx_ctx)
            result_val = self._capture_stage_result(wctx, agent_name)
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)
            perf_start = pctx.run_metrics.get("_perf_start", started_at)
            return {
                "status": "ok", "result": result_val,
                "queue_ms": queue_ms, "duration_ms": duration_ms,
                "finished_rel_ms": round((time.perf_counter() - perf_start) * 1000, 1),
            }
        except PipelineCancelledError:
            raise
        except Exception as e:
            return {"status": "failed", "error": str(e), "queue_ms": queue_ms,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 1)}
        finally:
            reset_request_context(token)

    def _execute_analysis_group_concurrent(self, group: dict, pctx: "PipelineContext",
                                           ctx: "RequestContext", query: str) -> None:
        """执行独立分析并发组：工作线程独立结果 → 主线程按步骤编号合并。

        - 超时后拒收迟到结果（弃用标记 + 降级占位），线程退出前仍占 executor 槽位；
        - 取消后停止提交新任务，等待中检测取消即抛出 PipelineCancelledError；
        - 一支失败不影响其余分支结果合并。
        """
        all_steps = group["steps"]
        mode = group.get("mode") or ("3way" if len(all_steps) >= 3 else "2way")
        pctx.run_metrics.setdefault("concurrency_groups", []).append(
            {"mode": mode, "requested": len(all_steps)})

        for s in all_steps:
            self._emit_progress("step_start", {"step": s["step"]})

        # 取消后不再提交任何新任务
        raise_if_cancelled()

        timeout = _stage_timeout_seconds()
        slots = max(1, len(all_steps))
        executor = ThreadPoolExecutor(max_workers=slots)
        submitted: list[tuple[dict, object, float]] = []
        results: list[tuple[dict, dict | None]] = []
        try:
            for s in all_steps:
                raise_if_cancelled()
                submit_ts = time.perf_counter()
                fut = executor.submit(self._run_group_branch, s, pctx, ctx, submit_ts)
                submitted.append((s, fut, submit_ts))

            for s, fut, submit_ts in submitted:
                step_num, agent_name = s["step"], s.get("agent", "")
                while True:
                    raise_if_cancelled()
                    if timeout and timeout > 0:
                        remaining = max(0.0, (submit_ts + timeout) - time.perf_counter())
                        wait_slice = min(0.05, max(0.0, remaining))
                    else:
                        remaining = None
                        wait_slice = 0.05
                    try:
                        res = fut.result(timeout=wait_slice)
                        results.append((s, res))
                        break
                    except _FuturesTimeout:
                        if remaining is not None and remaining <= 0.0:
                            # 超时：拒收迟到结果；线程退出前仍占用该 executor 槽位
                            pctx.abandoned_agents.add(agent_name)
                            pctx.errors.append(
                                f"Step {step_num} ({agent_name}) timeout after {timeout}s")
                            self._write_degradation(pctx, agent_name, f"超时（{timeout}s）")
                            pctx.run_metrics.setdefault("steps", []).append({
                                "step": step_num, "agent": agent_name,
                                "queue_ms": 0.0, "duration_ms": round(timeout * 1000, 1),
                                "status": "failed",
                            })
                            self._emit_progress("step_timing", {
                                "step": step_num, "agent": agent_name,
                                "duration_ms": round(timeout * 1000, 1),
                                "status": "failed", "queue_ms": 0.0,
                            })
                            self._emit_progress("step_error", {"step": step_num})
                            results.append((s, None))
                            break
                        continue
                    except Exception as e:
                        results.append((s, {"status": "failed", "error": str(e),
                                            "queue_ms": 0.0, "duration_ms": 0.0}))
                        break
        finally:
            executor.shutdown(wait=False)

        # 主线程按步骤编号合并结果（迟到线程的返回值不会被读取）
        for s, res in sorted(results, key=lambda pair: pair[0]["step"]):
            step_num, agent_name = s["step"], s.get("agent", "")
            if res is None:
                continue
            if res.get("status") == "ok":
                field = _STAGE_RESULT_FIELD.get(agent_name)
                if field and res.get("result") is not None:
                    setattr(pctx, field, res["result"])
                pctx.completed_steps.add(step_num)
                pctx.run_metrics.setdefault("steps", []).append({
                    "step": step_num, "agent": agent_name,
                    "queue_ms": res.get("queue_ms", 0.0),
                    "duration_ms": res.get("duration_ms", 0.0), "status": "ok",
                })
                if pctx.run_metrics.get("first_content_ms") is None:
                    pctx.run_metrics["first_content_ms"] = res.get("finished_rel_ms")
                self._emit_progress("step_done", {"step": step_num})
                self._emit_progress("step_timing", {
                    "step": step_num, "agent": agent_name,
                    "duration_ms": res.get("duration_ms", 0.0),
                    "status": "ok", "queue_ms": res.get("queue_ms", 0.0),
                })
            else:
                err = res.get("error") or "unknown error"
                pctx.errors.append(f"Step {step_num} ({agent_name}) failed: {err}")
                self._write_degradation(pctx, agent_name, str(err))
                pctx.run_metrics.setdefault("steps", []).append({
                    "step": step_num, "agent": agent_name,
                    "queue_ms": res.get("queue_ms", 0.0),
                    "duration_ms": res.get("duration_ms", 0.0), "status": "failed",
                })
                self._emit_progress("step_error", {"step": step_num})
                self._emit_progress("step_timing", {
                    "step": step_num, "agent": agent_name,
                    "duration_ms": res.get("duration_ms", 0.0),
                    "status": "failed", "queue_ms": res.get("queue_ms", 0.0),
                })

    @staticmethod
    def _write_degradation(pctx: PipelineContext, agent_name: str, reason: str) -> None:
        """向失败阶段对应的 pctx 结果字段写降级占位 {"error":...}。

        ReportAgent 识别 error 键渲染显式"本阶段不可用"，而非静默缺数据。
        未知 agent（无对应字段）仅记 errors，不写占位。
        """
        field = _STAGE_RESULT_FIELD.get(agent_name)
        if not field:
            return
        setattr(pctx, field, {
            "error": f"本阶段不可用（{reason}）",
            "stage": agent_name,
            "reason": reason,
        })

    def _run_sql(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """执行 SQL 查询（按 ctx.user_id 隔离数据层）+ 已确认口径的事实校验。"""
        from agents.analysis_facts import (
            build_facts_and_checks,
            build_spec_for_query,
            fact_blocking_enabled,
            lookup_dataset_revision,
        )
        spec = None
        clarification = ""
        try:
            # 结合用户原话 + 当前表语义生成口径；多个日期列/金额口径歧义时澄清
            spec, clarification = build_spec_for_query(
                ctx.query or task, ctx.user_id, ctx.primary_table)
        except Exception as e:
            logger.warning(f"AnalysisSpec parse failed: {e}")
        if clarification:
            pctx.clarification = clarification
            pctx.fact_summary = {"text": clarification, "facts": [], "verified": False,
                                 "clarification": True}
        if spec is not None:
            pctx.analysis_spec = spec.to_dict()

        result = self.sql_agent.run({
            "task": task,
            "user_id": ctx.user_id,
            # 主表名（DataResolver 选出）下传到 SQLAgent，让 get_enhanced_schema_text
            # 只暴露该表到 LLM prompt，避免同 user 其它数据集被意外 JOIN 污染。
            "primary_table": ctx.primary_table,
            "analysis_spec": pctx.analysis_spec,
        })
        pctx.sql_result = result
        pctx.run_metrics["sql_attempts"] = int(result.get("attempts", 0) or 0)
        pctx.run_metrics["semantic_repairs"] = int(result.get("semantic_repairs", 0) or 0)
        # SQLAgent 成功时返回 {"error": None, ...}，失败时 {"error": "msg", ...}。
        # 必须用 not result.get("error") 判断（key 恒存在，None 表示成功），
        # 不能用 "error" not in result（恒为 False，导致 dataframe_json 永不赋值）。
        if not result.get("error"):
            pctx.dataframe_json = result.get("dataframe_json", "[]")
            if spec is not None:
                try:
                    from database.duckdb_manager import init_duckdb
                    db = init_duckdb(user_id=ctx.user_id)
                    table = ctx.primary_table or getattr(db, "table_name", "") or spec.table
                    current_rev = lookup_dataset_revision(ctx.user_id, table)
                    reused = self._reuse_base_version(ctx, spec, current_rev)
                    if reused:
                        # 确定性复用：授权版本内、同口径/数据版本/计算版本的结构化结果
                        pctx.facts = list(reused.get("facts") or [])
                        pctx.checks = list(reused.get("checks") or [])
                        pctx.fact_summary = reused.get("summary") or {}
                        pctx.fact_published = bool((pctx.fact_summary or {}).get("verified"))
                        pctx.run_metrics["reused_structured_result"] = True
                        pctx.run_metrics["duplicate_calls"] = int(
                            pctx.run_metrics.get("duplicate_calls", 0)) + 1
                        pctx.run_metrics["_reused_payload"] = reused
                    else:
                        verdict = build_facts_and_checks(
                            spec,
                            sql=result.get("sql", ""),
                            sql_result=result,
                            db=db,
                            table=table,
                            current_revision=current_rev or None,
                            attempt=int(result.get("semantic_repairs", 0) or 0),
                            enforce=fact_blocking_enabled(),
                        )
                        pctx.facts = [fd.to_dict() for fd in verdict.get("facts", [])]
                        pctx.checks.extend(verdict.get("checks", []))
                        if verdict.get("recompute") is not None:
                            pctx.run_metrics["recompute_queries"] = int(
                                pctx.run_metrics.get("recompute_queries", 0)) + 1
                        summary = verdict.get("summary") or {}
                        if verdict.get("blocked"):
                            # 冲突样本不标"已核验"（旁路阶段仍保留摘要但去掉可信标识）
                            summary = {**summary, "verified": False}
                        pctx.fact_summary = summary
                        pctx.fact_published = bool(verdict.get("published")) and bool(
                            summary.get("verified"))
                        if verdict.get("blocked") and fact_blocking_enabled():
                            pctx.errors.append("事实校验存在冲突，已阻止对应事实发布")
                except Exception as e:
                    logger.warning(f"Fact verification failed: {e}")
                    pctx.checks.append({
                        "code": "fact_verification_error", "scope": "fact",
                        "status": "unverifiable", "fact_ids": [], "reason": str(e),
                        "repair_target": "", "attempt": 0,
                    })
        else:
            # 失败必须如实标记（此前不追加 errors → success 恒 True，工具路径
            # 与任务终态全被误导为成功）。报告仍照常生成（ReportAgent 渲染
            # 本阶段不可用），但顶层 success=False、任务终态 failed。
            pctx.errors.append(f"SQL 查询失败: {result.get('error')}")

    def _reuse_base_version(self, ctx: "RequestContext", spec, current_rev: str):
        """按 用户/会话/数据版本/规范化口径/计算版本 校验后复用基线版本结构化结果。"""
        if not ctx.base_version_id:
            return None
        try:
            from agents.version_reuse import reusable_from_version
            from memory.version_store import get_version
            base = get_version(ctx.user_id, ctx.base_version_id)
            ok, reason, payload = reusable_from_version(
                ctx.user_id, ctx.session_id, base, spec.to_dict(), current_rev or "")
            if ok:
                return payload
            logger.info(f"version reuse rejected: {reason}")
        except Exception as e:
            logger.warning(f"version reuse check failed: {e}")
        return None

    def _run_trend(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """执行趋势分析。"""
        if not pctx.dataframe_json or pctx.dataframe_json == "[]":
            pctx.trend_result = {"error": "No data from SQL agent for trend analysis"}
            return
        pctx.trend_result = self.trend_agent.run({
            "dataframe_json": pctx.dataframe_json,
            "task": task,
            "workflow": ctx.workflow,
        })

    def _run_product(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """执行产品分析。"""
        if not pctx.dataframe_json or pctx.dataframe_json == "[]":
            pctx.product_result = {"error": "No data from SQL agent for product analysis"}
            return
        pctx.product_result = self.product_agent.run({
            "dataframe_json": pctx.dataframe_json,
            "task": task,
            "workflow": ctx.workflow,
        })

    def _run_risk(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """执行风险分析。"""
        if not pctx.dataframe_json or pctx.dataframe_json == "[]":
            pctx.risk_result = {"error": "No data from SQL agent for risk analysis"}
            return
        pctx.risk_result = self.risk_agent.run({
            "dataframe_json": pctx.dataframe_json,
            "task": task,
            "workflow": ctx.workflow,
        })

    def _run_visualization(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """生成图表。"""
        extra = {
            "trend_summary": pctx.trend_result or {},
            "product_summary": pctx.product_result or {},
        }
        pctx.visualization_result = self.viz_agent.run({
            "dataframe_json": pctx.dataframe_json,
            "task": task,
            "extra_data": extra,
            # 图表知识库 owner 隔离：图表生成时记录归属用户
            "user_id": ctx.user_id,
            # 弃用标记实时读取：本阶段超时被放弃后，遗弃线程落库前自查止损
            "pipeline_context": pctx,
        })

    def _run_report(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """生成报告；有核验事实时以事实 ID 引用数值并由程序渲染/校验。"""
        reused = pctx.run_metrics.get("_reused_payload") or {}
        if reused.get("report_markdown"):
            # 跨轮确定性复用：同口径/同数据版本/同计算版本，跳过报告生成
            pctx.report_result = {
                "markdown": reused["report_markdown"],
                "title": pctx.title or task,
                "path": None,
                "verified": bool(pctx.fact_published),
                "fact_summary": pctx.fact_summary,
                "report_fallback": False,
                "reused_from_version": ctx.base_version_id,
            }
            pctx.run_metrics["duplicate_calls"] = int(
                pctx.run_metrics.get("duplicate_calls", 0)) + 1
            self._emit_progress("fact_summary", {
                "text": (pctx.fact_summary or {}).get("text", ""),
                "facts": (pctx.fact_summary or {}).get("facts", []),
                "verified": bool(pctx.fact_published),
                "version_id": ctx.base_version_id,
                "fallback": False,
            })
            return
        charts = pctx.charts
        result = self.report_agent.run({
            "task": task,
            "sql_result": pctx.sql_result or {},
            "trend_result": pctx.trend_result or {},
            "product_result": pctx.product_result or {},
            "risk_result": pctx.risk_result or {},
            "charts": charts,
            "title": pctx.title or task,
        })
        pctx.report_result = result
        if pctx.facts and pctx.analysis_spec:
            try:
                from agents.analysis_facts import facts_to_models, finalize_report
                from agents.analysis_spec import AnalysisSpec
                spec = AnalysisSpec.from_dict(pctx.analysis_spec)
                facts = facts_to_models(pctx.facts)
                fin = finalize_report(result.get("markdown", ""), spec, facts)
                pctx.checks.extend(fin.get("checks", []))
                updated = dict(result)
                updated["markdown"] = fin["markdown"]
                updated["fact_summary"] = pctx.fact_summary
                updated["report_fallback"] = bool(fin.get("fallback"))
                updated["verified"] = bool(pctx.fact_published)
                pctx.report_result = updated
                # 程序渲染摘要也经 progress 通道下发（与自由文本分开展示）
                self._emit_progress("fact_summary", {
                    "text": (pctx.fact_summary or {}).get("text", ""),
                    "facts": (pctx.fact_summary or {}).get("facts", []),
                    "verified": bool(pctx.fact_published),
                    "fallback": bool(fin.get("fallback")),
                })
            except Exception as e:
                logger.warning(f"Report fact verification failed: {e}")
                pctx.checks.append({
                    "code": "report_verification_error", "scope": "report",
                    "status": "unverifiable", "fact_ids": [], "reason": str(e),
                    "repair_target": "", "attempt": 0,
                })

    def _run_export(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """导出报告（事实校验冲突且启用拦截时禁止导出）。"""
        from agents.analysis_facts import fact_blocking_enabled
        if (fact_blocking_enabled() and pctx.analysis_spec
                and pctx.fact_summary is not None and not pctx.fact_published):
            pctx.export_result = {"error": "数值校验存在未解决冲突，禁止导出", "files": []}
            return
        self._run_export_inner(task, pctx, ctx)

    def _run_export_inner(self, task: str, pctx: PipelineContext, ctx: "RequestContext") -> None:
        """导出报告。

        导出格式按用户原始请求（ctx.query）解析：用户显式提到 Word/PDF/HTML/Markdown
        时只导出指定格式，否则回退默认 ["md","html"]。旧实现硬编码 ["md","html"]，使系统
        提示词宣传的 Word/PDF 永远不会产出（export_agent 本身支持 md/docx/pdf/html，且
        依赖库缺失时优雅降级，见 export_agent._docx_available/_pdf_available）。
        """
        report = pctx.report_result or {}
        markdown = report.get("markdown", "")
        title = report.get("title", "分析报告")
        if not markdown:
            pctx.export_result = {"error": "No report content to export", "files": []}
            return
        pctx.export_result = self.export_agent.run({
            "markdown": markdown,
            "title": title,
            "formats": self._resolve_export_formats(ctx.query),
        })

    @staticmethod
    def _resolve_export_formats(query: str) -> list[str]:
        """从用户请求文本解析要导出的格式；未指定时回退 ["md","html"]。"""
        text = (query or "").lower()
        found: list[str] = []
        for fmt, kws in (("docx", ("docx", "word")),
                         ("pdf", ("pdf",)),
                         ("html", ("html", "htm")),
                         ("md", ("markdown",))):
            if any(kw in text for kw in kws) and fmt not in found:
                found.append(fmt)
        return found or ["md", "html"]

    # ── Task System（#1）：进度持久化助手 + 续跑 ──

    @staticmethod
    def _capture_stage_result(pctx: PipelineContext, agent_name: str) -> dict | None:
        """取某 agent 在 pctx 的输出槽位结果（非 dict 槽位/未知 agent 返回 None）。"""
        field = _STAGE_RESULT_FIELD.get(agent_name)
        if not field:
            return None
        val = getattr(pctx, field, None)
        return val if isinstance(val, dict) else None

    def _persist_task_step(self, user_id: str, task_id: str, pctx: PipelineContext,
                           agent_names: list[str], *, dataframe_json: str | None = None) -> None:
        """逐步持久化：completed_steps + 指定 agent 的阶段结果（best-effort）。"""
        try:
            results = {}
            for a in agent_names:
                r = self._capture_stage_result(pctx, a)
                if r is not None:
                    # sql_query 条目的 dataframe_json 与 rec.dataframe_json 双份
                    # 大字段冗余：剥离，resume 时由快照字段单独回灌（见 resume）。
                    if a == "sql_query":
                        r = dict(r)
                        r.pop("dataframe_json", None)
                    results[a] = r
            update_progress(user_id, task_id,
                            completed_steps=sorted(pctx.completed_steps),
                            stage_results=results,
                            dataframe_json=dataframe_json)
        except Exception as e:
            logger.warning(f"Task step persist failed ({user_id}/{task_id}): {e}")

    def resume(self, task_id: str, user_id: str, session_id: str = "") -> dict:
        """从持久化任务续跑（#1）：回灌已完成步骤，只执行剩余步骤。

        与 run() 同一执行循环语义（_execute_step 阶段级容错/超时/降级全复用；
        并发组优化不启用——resume 走串行，正确性优先）。返回结构与 run() 一致。
        session_id 缺省回退任务记录的原会话（TaskRecord.session_id）——续跑
        产出要挂回发起分析的会话，前端据此跳转。
        """
        rec = get_task(user_id, task_id)
        if rec is None:
            # 不存在或越权统一按「无权访问」处理，不泄露存在性
            return {"error": f"任务不存在或无权访问: {task_id}", "success": False}
        session_id = session_id or rec.session_id
        if rec.status == "cancelled":
            return {"error": "任务已取消，请重新发起分析", "success": False}
        if not rec.plan:
            return {"error": "任务无有效计划，请重新发起分析", "success": False}

        # 1. 数据集一致性：DataResolver 重解析并与记录比对。
        #    数据集被删/换后仍拿旧计划续跑会静默产出错误结论，故必须显式拒绝。
        try:
            resolved = DataResolver.resolve(rec.query, user_id=user_id)
            resolved_name = resolved.get("name", "")
            csv_path = resolved.get("csv_path", "")
        except Exception as e:
            return {"error": f"数据集重新解析失败: {e}", "success": False}
        if resolved_name and rec.primary_table and resolved_name != rec.primary_table:
            return {
                "error": f"数据集已变化（原: {rec.primary_table}，现: {resolved_name}），请重新发起分析",
                "success": False,
            }
        if csv_path and os.path.exists(csv_path):
            from database.duckdb_manager import init_duckdb
            init_duckdb(csv_path=csv_path, user_id=user_id)

        ctx = RequestContext(user_id=user_id, session_id=session_id,
                             csv_path=csv_path,
                             dataset_name=rec.dataset_name or resolved_name,
                             dataset_desc=resolved.get("description", ""),
                             query=rec.query,
                             primary_table=rec.primary_table or resolved_name)
        pctx = PipelineContext(title=rec.title)
        self._init_run_metrics(pctx)
        ctx.workflow = WorkflowRunner(pctx.journal, pctx.stage_cache)

        # 2. 回灌已完成步骤：dataframe_json 快照 + 各阶段结果 + completed_steps
        pctx.dataframe_json = rec.dataframe_json or ""
        for agent_name, result in (rec.stage_results or {}).items():
            field = _STAGE_RESULT_FIELD.get(agent_name)
            if field and isinstance(result, dict):
                setattr(pctx, field, result)
        pctx.completed_steps = set(rec.completed_steps or [])

        # 3. 只执行剩余步骤（失败步骤不进 completed_steps，依赖者自动跳过；
        #    与 run/run_stream 共用同一并发组执行逻辑）
        remaining_plan = [s for s in rec.plan
                          if s.get("step", 0) not in pctx.completed_steps]
        parallel_group = self._detect_analysis_concurrency_group(remaining_plan)
        pctx.run_metrics["_plan_ready_perf"] = time.perf_counter()
        try:
            for step in rec.plan:
                try:
                    raise_if_cancelled()
                except PipelineCancelledError:
                    logger.info(f"Resume cancelled at step {step.get('step', 0)}")
                    raise
                agent_name = step.get("agent", "")
                step_num = step.get("step", 0)
                if step_num in pctx.completed_steps:
                    continue
                if not self._deps_ready(step, pctx):
                    logger.warning(f"Resume: step {step_num} deps not ready, skipping")
                    continue
                if parallel_group and step_num == parallel_group["head_step_num"]:
                    self._execute_analysis_group_concurrent(parallel_group, pctx, ctx, rec.query)
                    self._persist_task_step(
                        user_id, task_id, pctx,
                        [s.get("agent", "") for s in parallel_group["steps"]])
                    continue
                if parallel_group and step_num in parallel_group["member_step_nums"]:
                    continue
                logger.info(f"Resume executing step {step_num}: {agent_name} - "
                            f"{step.get('task', rec.query)}")
                status = self._execute_step(step, pctx, ctx)
                if status == "ok":
                    self._persist_task_step(
                        user_id, task_id, pctx, [agent_name],
                        dataframe_json=pctx.dataframe_json if agent_name == "sql_query" else None)
        except PipelineCancelledError:
            try:
                update_progress(user_id, task_id,
                                completed_steps=sorted(pctx.completed_steps),
                                status="cancelled")
            except Exception as e:
                logger.warning(f"Resume cancel persist failed: {e}")
            raise

        # 4. 终态
        try:
            update_progress(user_id, task_id,
                            completed_steps=sorted(pctx.completed_steps),
                            status="completed" if pctx.success else "failed")
        except Exception as e:
            logger.warning(f"Resume final persist failed: {e}")

        return {
            "query": rec.query,
            "title": pctx.title,
            "reasoning": "",
            "plan": rec.plan,
            "results": pctx,
            "errors": pctx.errors,
            "report": pctx.report_result or {},
            "exports": pctx.export_result or {},
            "dataset": {
                "name": ctx.dataset_name,
                "csv_path": ctx.csv_path,
            },
            "success": pctx.success,
            "task_id": task_id,
            "session_id": session_id,
            "resumed": True,
            "run_metrics": self._finalize_run_metrics(pctx),
        }

    # ── 计划生成 ──

    def _create_plan(self, query: str, history: list[dict] | None = None) -> dict:
        """使用 LLM 生成执行计划。"""
        messages = [{"role": "system", "content": PLANNER_SYSTEM_PROMPT}]
        # 注入历史上下文
        if history:
            history_text = self._format_history(history)
            if history_text:
                messages.append({
                    "role": "system",
                    "content": f"[之前的对话历史]\n{history_text}\n请结合以上历史上下文理解用户的新问题。",
                })
        messages.append({"role": "user", "content": f"请为以下用户问题制定分析计划：\n{query}"})
        try:
            # #5 结构校验：plan/agent/depends_on 不符合契约时携带错误重试 1 次；
            # 仍失败返回 None → {} → 调用方走 _default_plan 兜底（行为不变）。
            plan_data = self._call_llm_with_schema(messages, PLAN_SCHEMA)
            return plan_data or {}
        except Exception as e:
            logger.warning(f"Plan generation failed: {e}")
            return {}

    def _default_plan(self, query: str) -> list[dict]:
        """当 LLM 规划失败时的默认计划。"""
        query_lower = query.lower()
        plan = [
            {"step": 1, "agent": "sql_query", "task": query, "depends_on": []},
        ]
        step = 2

        # 根据关键词自动添加步骤
        if any(w in query_lower for w in ["趋势", "trend", "增长", "下降", "变化", "月度", "monthly"]):
            plan.append({"step": step, "agent": "trend_analysis", "task": "趋势分析", "depends_on": [1]})
            step += 1

        if any(w in query_lower for w in ["产品", "product", "top", "卖", "销量", "利润",
                                           "分布", "占比", "对比", "排名", "人口", "流量",
                                           "区域", "分组", "类别", "哪个", "哪些"]):
            plan.append({"step": step, "agent": "product_analysis", "task": "分组对比分析", "depends_on": [1]})
            step += 1

        if any(w in query_lower for w in ["风险", "risk", "异常", "anomaly", "问题", "下降"]):
            plan.append({"step": step, "agent": "risk_analysis", "task": "风险分析", "depends_on": [1]})
            step += 1

        if any(w in query_lower for w in ["图", "chart", "visual", "可视化"]):
            plan.append({"step": step, "agent": "visualization", "task": "图表生成", "depends_on": [1]})
            step += 1

        if any(w in query_lower for w in ["报告", "report", "分析", "总结", "汇总"]):
            plan.append({"step": step, "agent": "report", "task": "生成分析报告", "depends_on": [1]})
            step += 1

        # 确保至少有 trend + 分组对比 + report 作为最完整的分析
        if len(plan) <= 1:
            plan.extend([
                {"step": 2, "agent": "trend_analysis", "task": "趋势分析", "depends_on": [1]},
                {"step": 3, "agent": "product_analysis", "task": "分组对比分析", "depends_on": [1]},
                {"step": 4, "agent": "visualization", "task": "图表生成", "depends_on": [2, 3]},
                {"step": 5, "agent": "report", "task": "生成分析报告", "depends_on": [4]},
            ])

        return plan
