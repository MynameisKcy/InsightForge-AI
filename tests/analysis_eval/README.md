# 分析质量评测（tests/analysis_eval）

两套测试回答不同问题：

- **离线（默认，进 CI，秒级、无网络）**：合成 fixture + 真实 DuckDB 执行 golden SQL
  + 确定性 grader/指标聚合。通过率只反映程序与评测系统自身行为，不代表模型准确率。
- **真实模型（手动门控，`-m analysis_eval`）**：`scripts/quality_eval.py` 走 `/api/chat`，
  固定模型/提示词 commit/数据 revision/采样参数与费用上限，产出 `logs/eval_runs/*.json`。

## 结构

| 文件 | 作用 |
|---|---|
| `fixtures/*.csv` | 冻结合成数据（sales/students/hr/equipment，年份写死） |
| `_generate_fixtures.py` | 一次性生成脚本（不参与运行） |
| `cases.py` | 48 题标准题库（期望形态、oracle 引用、golden SQL） |
| `oracle.py` | 独立 pandas 参考实现（不复用 agents/，不依赖 LLM） |
| `frozen_expected.json` | oracle 结果冻结快照，防止 fixture/题库漂移 |
| `graders.py` | scalar/table/ranking/refusal/chat 判定、数字抽取与单位归一、首个错误阶段 |
| `replay.py` | 离线回放（真实 DuckDB）与参考回答渲染 |
| `report.py` | 指标聚合：传输完成率、整题正确率、数字准确率/覆盖率、校验效果、性能与费用 |
| `test_oracle.py` / `test_graders.py` / `test_offline_replay.py` | 离线测试 |

## 运行

```bash
python -m pytest tests/analysis_eval -q                      # 离线（CI 默认）
# 真实模型需使用预先授权的评测账号（其 user_id 在服务端 INSIGHTFORGE_MODEL_USER_IDS 白名单内）
EVAL_ACCOUNT=eval_user EVAL_PASSWORD=... \
  python -m pytest tests/analysis_eval/test_live_accuracy.py -m analysis_eval -v -s
EVAL_ACCOUNT=eval_user EVAL_PASSWORD=... python scripts/quality_eval.py --max-cases 5
# 也可传 --account/--password（未提供账号时兼容注册临时用户）
```

## 口径

- 金额按分比较（abs 0.01）；百分比按展示位数（1 位小数 → 0.05 个百分点）。
- 分组按键对齐；排名题检查顺序，数值并列可互换。
- 观察项（join）不计入主正确率分母，单列 `observations`。
- 无样本指标返回 `null`；失败耗时不混入成功分位数；缺 METRICS 标未知。
- 自由文本未能可靠解析时记人工复核，复核前不记正确。
