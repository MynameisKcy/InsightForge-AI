<p align="center"><picture><source
  media="(max-width: 760px)" srcset="./assets/readme/cover-mobile.webp"><img
  align="top" width="100%" src="./assets/readme/cover.webp" alt="InsightForge AI · 多智能体数据分析平台 · 用自然语言查数、绘图，核对分析结论"></picture><a href="#分析示例"><picture><source
  media="(max-width: 760px)" srcset="./assets/readme/nav-demo-mobile.webp"><img
  align="top" width="25%" src="./assets/readme/nav-demo.webp" alt="分析示例"></picture></a><a href="#快速开始"><picture><source
  media="(max-width: 760px)" srcset="./assets/readme/nav-start-mobile.webp"><img
  align="top" width="25%" src="./assets/readme/nav-start.webp" alt="快速开始"></picture></a><a href="#系统设计"><picture><source
  media="(max-width: 760px)" srcset="./assets/readme/nav-design-mobile.webp"><img
  align="top" width="25%" src="./assets/readme/nav-design.webp" alt="系统设计"></picture></a><a href="#项目文档"><picture><source
  media="(max-width: 760px)" srcset="./assets/readme/nav-docs-mobile.webp"><img
  align="top" width="25%" src="./assets/readme/nav-docs.webp" alt="项目文档"></picture></a></p>

<p align="center">
  <a href="https://github.com/MynameisKcy/InsightForge-AI/actions/workflows/ci.yml"><img alt="dev 分支 CI" src="https://github.com/MynameisKcy/InsightForge-AI/actions/workflows/ci.yml/badge.svg?branch=dev"></a>
  <a href="./pyproject.toml"><img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-90bee7?labelColor=142638"></a>
  <a href="https://github.com/MynameisKcy/InsightForge-AI/stargazers"><img alt="GitHub Stars" src="https://img.shields.io/github/stars/MynameisKcy/InsightForge-AI?style=flat&amp;color=76f1d9&amp;labelColor=142638"></a>
  <a href="https://github.com/MynameisKcy/InsightForge-AI/forks"><img alt="GitHub Forks" src="https://img.shields.io/github/forks/MynameisKcy/InsightForge-AI?style=flat&amp;color=76f1d9&amp;labelColor=142638"></a>
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-ffbc63?labelColor=142638"></a>
</p>

**InsightForge AI** 是一个基于 LangChain 和 LangGraph 的多智能体数据分析平台。上传 CSV、Excel 或接入数据库后，你可以直接提问，让智能助手查数、分析趋势、比较分组和发现异常。拿到报告后，还可以查看关键指标的计算依据，再导出给团队。

[核验原理](#数字如何核验) · [API 接入](#接入自己的应用) · [评估与基准](#评估与基准) · [界面展示](docs/INTERFACE_SHOWCASE.md)

## 分析示例

### 同比增长 73%，怎么算的？

把 [sales.csv](tests/analysis_eval/fixtures/sales.csv) 上传到工作台，试着核对一份年度销售报告。

> 分析 2025 年销售额同比增长了多少，列出两年的销售额和计算依据。

<picture>
  <source media="(max-width: 540px)" srcset="./assets/readme/workbench-mobile.webp">
  <source media="(prefers-reduced-motion: reduce)" srcset="./assets/readme/workbench.webp">
  <img width="100%" src="./assets/readme/workbench-demo.webp" alt="工作台演示。发送年度销售问题，查看两年销售额，点击查看依据展开同比公式、数据版本与校验状态。">
</picture>

<sub>离线回放使用项目的工作台前端和 120 条合成订单。金额、公式及校验状态由项目代码计算，对话响应与操作节奏为演示编排。<a href="./assets/readme/workbench.webp">查看静态大图</a> · <a href="./docs/INTERFACE_SHOWCASE.md">浏览明暗主题</a></sub>

在已核验的摘要中点 **查看依据 · 同比增长**，可以看到计算所用的两期金额。这里的销售额按每行「数量 × 单价」求和，日期取订单日期。

| 2024 年销售额 | 2025 年销售额 | 净增额 | 同比增长 |
| ---: | ---: | ---: | ---: |
| 96.75 万元 | 167.40 万元 | 70.65 万元 | **73.0%** |

同比增长率以去年为基数，计算过程为 `(167.40 − 96.75) ÷ 96.75 × 100% ≈ 73.0%`。

### 增长集中在哪个月

> 按月对比两年的销售额，找出净增额最大的月份。没有记录的月份请留空。

<picture>
  <source media="(max-width: 640px)" srcset="./assets/readme/sales-2025-mobile.webp">
  <img width="100%" src="./assets/readme/sales-2025.webp" alt="2024 和 2025 年月度销售额对比。6 月由 10.30 万元增至 50.10 万元，净增 39.80 万元，占全年净增额的 56.3%。2024 年 8 月和 2025 年 5 月无记录。">
</picture>

在两年都有记录的月份里，**6 月增量最大**。当月销售额从 10.30 万元升至 50.10 万元，净增 39.80 万元，占全年净增额的 **56.3%**。

继续追问「2025 年 6 月哪款产品的销售额最高？」可以查到，**数据洞察模块**当月卖出 304 件，单价 1,500 元，合计 45.60 万元，占当月销售额的 **91.0%**。要判断增长是否来自促销，还需要活动记录。

> [!NOTE]
> **复算通过也要看数据是否完整。** 2024 年 8 月和 2025 年 5 月都没有订单记录。年度同比按表内已有记录计算，不能据此认定缺失月份的销售额为零。

<details>
<summary><b>在本机复算这组数字，无需调用大模型</b></summary>

安装项目依赖后，从仓库根目录启动 Python，运行以下代码。示例使用 DuckDB 直接读取合成数据，无需登录或配置模型密钥。

```python
import duckdb
from utils.path_tool import get_abs_path

db = duckdb.connect(":memory:")
db.read_csv(get_abs_path("tests/analysis_eval/fixtures/sales.csv")).create("sales")
print(db.sql("""
    SELECT year(订单日期) AS 年份, count(*) AS 记录数,
           sum(数量 * 单价) AS 全年销售额,
           sum(数量 * 单价) FILTER (WHERE month(订单日期) = 6) AS 六月销售额
    FROM sales GROUP BY 1 ORDER BY 1
"""))
print(db.sql("""
    SELECT 产品, sum(数量) AS 件数, sum(数量 * 单价) AS 销售额
    FROM sales
    WHERE 订单日期 >= DATE '2025-06-01' AND 订单日期 < DATE '2025-07-01'
    GROUP BY 产品 ORDER BY 销售额 DESC
"""))
```

第一条查询按年汇总，2024 年有 50 条订单，2025 年有 70 条。第二条查询按产品拆解 6 月销售额。上面的对比图由[绘图脚本](assets/readme/generate.py)从同一份 CSV 生成。

</details>

### 换一个行业，试试这些问题

下表提供另外三份合成数据和参考答案。每次先上传对应文件，再把问题粘贴到工作台。

| 数据集 | 可以直接提问 | 如何核对 |
| --- | --- | --- |
| [学生成绩 · 76 行](tests/analysis_eval/fixtures/students.csv) | 数学平均分是多少？空成绩不计入分母。 | 26 条数学记录中有 2 条空值。1,764 ÷ 24 = **73.50 分**。 |
| [人力资源 · 100 行](tests/analysis_eval/fixtures/hr.csv) | 哪个部门的离职占比最高？比整体高多少？ | 销售部 5/20，全体 13/100，相差 **12 个百分点**。数据未注明统计周期。 |
| [设备监测 · 150 行](tests/analysis_eval/fixtures/equipment.csv) | 最高温度是多少？告警和离线各有几条记录？ | 最高 **93.5 ℃**，告警和离线各 5 条。多条告警可能指向同一次故障。 |

## 快速开始

下文使用 `dev` 分支，包含示例数据、指标核验和分析版本接口。运行以下示例需要 [DashScope API Key](https://dashscope.console.aliyun.com/apiKey)，以及 Python 3.10+ 或 Docker Compose。

### 1. 准备项目

```bash
git clone --branch dev https://github.com/MynameisKcy/InsightForge-AI.git
cd InsightForge-AI
cp .env.example .env
```

在项目根目录编辑 `.env`。首次在本机创建账号时临时开启注册。如果已有账号，保留关闭状态即可。

```dotenv
DASHSCOPE_API_KEY=你的百炼密钥
INSIGHTFORGE_ALLOW_REGISTRATION=true
```

### 2. 启动工作台

**本地 Python** 用户可以用 Conda 创建独立环境。

```bash
conda create -n AnalysisAgent python=3.11 -y
conda activate AnalysisAgent
python -m pip install -r requirements.txt
python -m api.fastapi_server
```

<details>
<summary><b>使用 Docker Compose 启动，跳过本地 Python 安装</b></summary>

在项目根目录运行以下命令。

```bash
docker compose up -d --build
docker compose ps
```

工作台和 [Jaeger](http://127.0.0.1:16686) 默认只对本机开放。持久化目录、模型端点与追踪配置见 [Compose 文件](docker-compose.yml)和[部署指南](docs/DEPLOYMENT.md)。

</details>

### 3. 授权并上传数据

1. 打开 [本机工作台](http://127.0.0.1:8502)，注册并登录。用同一浏览器访问 [当前账号信息](http://127.0.0.1:8502/api/me)，复制 `user_id` 的值。
2. 在 `.env` 中关闭注册，填入刚才复制的用户 ID。多个 ID 用英文逗号隔开。

   ```dotenv
   INSIGHTFORGE_ALLOW_REGISTRATION=false
   INSIGHTFORGE_MODEL_USER_IDS=你的用户ID
   ```

3. 重启 Python 服务，或重新执行 `docker compose up -d`。在 **设置 → 数据集 → 上传 CSV / Excel** 选择 [sales.csv](tests/analysis_eval/fixtures/sales.csv)。列表出现 **120 行** 后，返回对话粘贴<a href="#分析示例">示例问题</a>。

<details>
<summary><b>常见问题 · 注册关闭、模型返回 403、数据集选错、报告格式</b></summary>

- **提示「当前服务已关闭公开注册」**　检查注册开关是否已随服务启动加载。Docker 修改环境变量后需要重新执行 `docker compose up -d`。
- **已登录但模型服务返回 403**　核对 [登录账号的 ID](http://127.0.0.1:8502/api/me) 是否在服务端授权列表中。账号名、昵称和用户 ID 是不同字段。
- **有多份同名字段的表格**　在问题中写明文件名。快速查询遇到多张候选表又无法匹配时，会请你在对话中指定文件。可在「设置 → 数据集」中展开字段结构。
- **想要可编辑的报告**　在问题里明确写「导出 Word」。流水线执行导出步骤时，如未指定格式，默认生成 Markdown 和 HTML。也可以在报告下方选择 PDF 或其他格式。

</details>


## 系统设计

<picture>
  <source media="(max-width: 640px)" srcset="./assets/readme/layers-mobile.webp">
  <img width="100%" src="./assets/readme/layers.webp" alt="系统分为数据与知识、规划与分析、图表与报告三层。底层连接 DuckDB 与知识库，中层共享查询结果和校验记录，上层输出交互图表和报告。">
</picture>

### 智能助手如何选择工具

同一段对话里，问一个术语、查一个数字和生成整份报告需要的工具不同。[智能助手](agent/react_agent.py)判断本轮意图后，按[工具目录](agent/tools/agent_tools.py)决定模型可见的工具范围。意图分类失败时有规则回退。

| 用户提问 | 处理路径 | 设计取舍 |
| --- | --- | --- |
| 「公司怎么定义有效订单？」 | 对话与知识检索 | 上传业务规则后，系统可以从知识库检索定义。启用混合检索时结合向量相似度与 BM25 关键词匹配，再合并排名、精排。 |
| 「华东有多少条订单？」 | 快速查询 | 先定位数据集，读取相关表结构并取数。问题无法区分候选表时先澄清，避免查错表。 |
| 「比较各区域销售趋势并生成报告。」 | 分析流水线 | 助手调用 `run_full_analysis`。规划器选择需要的步骤，向工作台推送进度、图表和报告。 |

[工具分级设计](docs/adr/0004-tool-intent-tier-catalog.md) · [数据集消歧](docs/adr/0005-quick-path-dataset-disambiguation.md) · [混合检索实现](rag/rag_service.py)

### 智能体如何协作

[PlannerAgent](agents/planner_agent.py) 生成带依赖关系的执行计划。[PipelineContext](agents/pipeline_context.py) 保存查询结果、分析口径、校验记录和各阶段输出，供后续步骤直接读取。

| 负责的阶段 | 源码入口 | 关键行为 |
| --- | --- | --- |
| 取数 | [SQLAgent](agents/sql_agent.py) | 根据字段结构生成 SQL，执行后把结果写入 `dataframe_json`。有明确口径时，还会检查筛选和时间范围。 |
| 分析 | [AnalysisAgent](agents/analysis_agent.py) | 通过[分析模块](analysis/analysis_module.py)分别计算趋势、分组差异和异常值。满足依赖条件的独立步骤可并发执行。 |
| 可视化 | [VisualizationAgent](agents/visualization_agent.py) | 读取本轮查询结果，用 Plotly 生成可交互图表，在对话中展示。 |
| 报告 | [ReportAgent](agents/report_agent.py) | 汇总各阶段输出。已有核验数据时，流水线会检查报告中的指标与百分比。 |
| 导出 | [ExportAgent](agents/export_agent.py) | 解析报告中的标题、表格和图表引用，为不同格式生成文件。图表可通过 Kaleido 渲染为 PNG。 |

<details>
<summary><b>执行细节 · 哪些步骤能并发？中途失败怎么办？</b></summary>

默认的 `3way` 调度会检查趋势、分组对比和异常检测三个步骤。它们在计划中具有相同依赖时，可以共用取数结果并发分析，再按步骤汇总。也可以用 `ANALYSIS_CONCURRENCY_MODE` 选择两路 `2way` 或串行 `serial`。

某个阶段失败或超时时，规划器记录该阶段不可用，跳过依赖未满足的步骤，其他独立步骤仍可继续。超时后，正在执行的模型请求可能仍会完成。任务中心可以读取已保存的计划和进度，对满足恢复条件的任务续跑剩余步骤。

[调度与复用测试](tests/test_scheduling_efficiency.py) · [阶段容错测试](tests/test_pipeline_fault_tolerance.py) · [任务恢复接口](api/routes/tasks.py)

</details>

<details>
<summary><b>数据与记忆 · 表格、文档和历史对话分别存在哪里？</b></summary>

- **结构化数据**　[数据集服务](database/dataset_service.py)接收 CSV、XLSX、XLS，单个文件上限为 100 MB。DuckDB 按用户创建内存实例，也可通过[外部数据源](database/external_sources.py)接入 PostgreSQL 和 MySQL。
- **业务知识**　在「设置 → 知识库」上传业务文档。ChromaDB 保存向量索引，检索时区分用户私有内容和公共知识。扫描件需要先提取文字。
- **会话记忆**　同一会话使用近期对话和压缩摘要，让「上面的产品」等追问有上下文。长期记忆按用户召回相关历史摘要，设计见[两级记忆决策记录](docs/adr/0003-two-tier-memory-session-and-user-scoped.md)。
- **分析产物**　图表、报告与导出文件按用户分目录保存。下载时由[鉴权路由](api/routes/analysis.py)检查归属，详见[产物路径实现](utils/report_paths.py)。

</details>

## 数字如何核验

一条 SQL 能运行，仍可能漏掉地区条件、算错同期，或只返回一个无法复核的百分比。以开头的年度同比为例，系统会保留从问题到结论的中间结果。

1. **确认口径。** [口径解析器](agents/analysis_spec.py)识别日期列、指标表达式、聚合方式、筛选条件与期间。若下单日期和付款日期都适用，会要求明确使用哪一列。
2. **检查查询。** [只读检查](database/safety.py)用 sqlglot 解析语法树，限制写入、多语句和受限函数。[语义检查](agents/analysis_facts.py)另行检查查询是否覆盖两个年度、筛选条件和汇总粒度。生成 SQL 最多执行三次，其中语义修正最多一次。
3. **独立复算。** 程序按已确认的口径构造另一条只读查询，在同一版数据上取出本期和同期金额，再计算同比。同期为零或缺失时明确说明无法计算。
4. **检查报告。** 有核验数据时，程序会检查报告是否改写了数值、遗漏了关键数字，或在缺乏依据时断言因果关系。发现冲突后可回退到程序生成的摘要，把缺少证据的解释列为待验证假设。

> [!IMPORTANT]
> **核验有适用范围。** 当前重点覆盖单表自然年汇总与相邻年度同比。地区排行、环比等问题仍可分析，但不在这套自动核验的范围内。取数冲突默认记录，设置 `ANALYSIS_FACT_BLOCKING=1` 可启用对确定性冲突的拦截。只读检查与资源限额也不提供进程级隔离。

<details>
<summary><b>读一个真实测试 · 模型把 23.6% 写成了 23.7%</b></summary>

[报告校验测试](tests/test_analysis_facts.py)构造了另一组数据，华东销售额从 100 元增到 123.60 元。测试故意把报告里的同比写成 23.7%，检查程序能否识别冲突、回退到 23.6%，并移除错误数字。另一个用例把增长归因于天气，检查这句话是否被移到「待验证假设」。

```bash
python -m pytest tests/test_analysis_facts.py -k report_rewrite -q
```

</details>

## 接入自己的应用

网页使用 FastAPI 的 SSE 接口。需要保存分析版本、查看数字依据或复用已有结果时，可以直接使用 JSON 接口。调用前需登录，涉及模型的请求还需账号授权。

| 场景 | 请求 | 返回内容 |
| --- | --- | --- |
| 流式对话 | `POST /api/chat` | 会话 ID、分析步骤、正文、图表链接与完成事件 |
| 获取完整分析 | `POST /api/analysis` | 同步 JSON，成功保存后包含 `version_id` |
| 查看指标依据 | `GET /api/analysis/versions/{version_id}/facts/{fact_id}` | 计算口径、公式、输入值和校验状态 |
| 局部重算 | `POST /api/analysis/versions/{version_id}/changes` | 版本、摘要与重算统计 |
| 恢复任务 | `POST /api/tasks/{task_id}/resume` | 接续已保存的步骤，同步返回分析结果 |

<details>
<summary><b>版本接口示例 · 先按季度重算，再换折线图</b></summary>

假设一次年度分析已经保存了明确的日期、指标和数据版本。向该版本的 `changes` 接口提交下面的 JSON，服务会按季度重新取数并对齐同期。缺少订单的季度保留为无数据。

```json
{
  "request_id": "sales-quarter-01",
  "query": "改成按季度看"
}
```

用响应中**新的** `version_id` 替换 URL 里的版本号，再提交第二个请求。

```json
{
  "request_id": "sales-chart-02",
  "query": "换成折线图"
}
```

如果数据版本有效且已有可用横轴，第二次只更新图表配置，返回的 `recomputed` 字段为 `{"sql_queries": 0, "report_generated": false}`。同一请求重试时复用原 `request_id`，改变操作时使用新 ID。基线已过期时返回 HTTP 409，避免较晚完成的请求覆盖新版本。

[版本接口](api/routes/analysis.py) · [变更解析与复用](agents/analysis_changes.py) · [完整链路测试](tests/test_analysis_changes.py)

</details>

<details>
<summary><b>流式接入与排障 · 首次响应、步骤耗时、Token 和费用</b></summary>

客户端按 SSE 帧读取响应。`[SESSION]` 返回对话标识，后续请求带上 `session_id` 可延续上下文。`[STEP:…]` 提供步骤和核验摘要，`[STEP_TIMING:…]` 提供阶段耗时，`[CHART:…]` 指向当前用户的图表。正常结束时收到 `[DONE]`，遇到 `[ERROR]` 应单独处理。

配置 `OTEL_EXPORTER_OTLP_ENDPOINT` 后，可用 `[TRACE]` 中的标识在 Jaeger 中定位模型调用、SQL 执行或知识检索的耗时。工作台的「设置 → 会话统计」展示 Token 消耗和估算成本。

[流协议定义](utils/sse_protocol.py) · [服务端推送](api/chat_stream.py) · [可观测性指南](docs/OBSERVABILITY.md)

</details>

## 评估与基准

<picture>
  <source media="(max-width: 640px)" srcset="./assets/readme/coverage-mobile.webp">
  <img width="100%" src="./assets/readme/coverage.webp" alt="分析题库共 48 题。基础、聚合、时间、分组、异常、多轮、非销售、不可回答共 46 题参与计分，另有 2 道跨表观察题。">
</picture>

**离线回放验证评测程序，在线评测衡量模型表现。** [标准题库](tests/analysis_eval/cases.py)覆盖 4 份合成数据，共 446 行。离线回放使用 DuckDB 执行参考 SQL，与[独立的 pandas 实现](tests/analysis_eval/oracle.py)对照。其中 46 题计入主正确率，另有 2 道跨表观察题单独统计。

版本接口测试会注册测试账号。请在独立测试环境运行，或先将环境变量 `INSIGHTFORGE_DATABASE_DIR` 指向单独的测试目录。

```bash
# 离线回放、参考答案和评分规则
python -m pytest tests/analysis_eval -q

# 指标核验、依据查询与多轮版本变更
python -m pytest tests/test_analysis_facts.py tests/test_analysis_provenance.py tests/test_analysis_changes.py -q
```

| 要验证什么 | 关注哪些结果 |
| --- | --- |
| 回答是否准确 | 整题正确率、数字准确率和覆盖率。自由文本无法可靠判定时，留给人工复核。 |
| 检索是否找到依据 | [历史记录](docs/BENCHMARK.md)中，受控语料的 20 条问题均命中目标关键词。回答是否忠实于原文另由 RAG 质量评测检查。 |
| 用户等待了多久 | 分开统计首个有效内容和请求完成时间的 P50、P95、P99，单列失败耗时、Token 和费用。 |

<details>
<summary><b>运行在线评测 · 需要模型凭据，可能产生费用</b></summary>

分析质量与响应时间评测需要先启动服务。通过环境变量 `EVAL_ACCOUNT` 和 `EVAL_PASSWORD` 提供已授权的专用评测账号。下列命令先用少量样本检查能否跑通。

```bash
python scripts/quality_eval.py --base-url http://127.0.0.1:8502 --max-cases 5
python scripts/benchmark.py --base-url http://127.0.0.1:8502 --max-queries 1 --iterations 1
```

知识检索与回答质量使用[受控语料](tests/rag_eval/eval_knowledge.md)，分别运行。

```bash
python -m pytest tests/rag_eval/test_rag_retrieval_hit.py -m rag_eval -v
python -m pip install -r requirements-eval.txt
python -m pytest tests/rag_eval/test_rag_quality.py -m rag_eval -v -s
```

比较两个版本时，固定模型、提示词、数据版本与采样参数，增加样本量后再比较延迟分位数。详见[评分口径](tests/analysis_eval/README.md)和[基准说明](docs/BENCHMARK.md)。

</details>

## 项目文档

| 想做什么 | 从这里开始 |
| --- | --- |
| 了解产品 | [界面展示](docs/INTERFACE_SHOWCASE.md) · [版本记录](docs/CHANGELOG.md) · [示例数据](tests/analysis_eval/fixtures/) |
| 配置和部署 | [配置说明](docs/CONFIGURATION.md) · [部署指南](docs/DEPLOYMENT.md) · [安全说明与能力边界](docs/SECURITY_AND_LIMITATIONS.md) |
| 理解设计 | [架构总览](docs/ARCHITECTURE.md) · [核心设计](docs/DESIGN_DETAILS.md) · [架构决策记录](docs/adr/) |
| 接入或扩展 | [HTTP API](docs/API_REFERENCE.md) · [项目结构](docs/PROJECT_STRUCTURE.md) · [智能体工具](agent/tools/) |
| 验证和排障 | [测试指南](docs/TESTING.md) · [性能基准](docs/BENCHMARK.md) · [可观测性](docs/OBSERVABILITY.md) |

<p align="center">
  <strong>InsightForge AI</strong>　·　<a href="./LICENSE">MIT License</a>　·　<a href="https://github.com/MynameisKcy/InsightForge-AI/issues">反馈问题</a>　·　<a href="https://star-history.com/#MynameisKcy/InsightForge-AI&amp;Date">Star 趋势</a>　·　<a href="#分析示例">返回示例 ↑</a>
</p>
