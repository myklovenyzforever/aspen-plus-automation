# 自然语言 Aspen Plus 工作流

这份参考说明把用户的中文工艺描述转换成可执行的工作顺序。它是通用 Aspen Skill 的流程约定，不依赖任何外部标注目录。

## 输入

先从用户原话提取：工艺目的、组分、反应、进料、模块、连接、目标、限制、单位、输出指标和现有案例路径。明确区分三类内容：

- 用户明确给出的事实；
- 根据化工常识提出、等待确认的假设；
- 尚未知道、会阻止建模的字段。

将已确认内容写入 JSON 规格的 `name`、`property_method`、`components`、`streams`、`blocks`、`connections`、`results`，把假设写入 `assumptions`。每个流股至少需要温度、压力、总流量、单位和组成；每个模块需要唯一 ID 和 Aspen 模型类型。

## 创建 Aspen 自动化工作流任务

只有用户明确要求创建、新建或建立 Aspen 自动化工作流任务时，才进入任务创建流程。仅讨论 Aspen、Calculator、BKP 或结果不触发新任务。

1. 从触发消息和当前线程提取任务名、工艺目的、用户事实、工程假设、未知项、相关文件、授权范围和验收目标。
2. 用 Skill 的实际安装目录作为 $skillRoot 后运行 `python -B "$skillRoot/scripts/create_task_workspace.py" --task-name "任务名" --task-root "D:\work\任务文件夹"`。脚本在指定任务根目录中扫描一级任务目录，取最大数字前缀加一，从 `001` 开始，并返回 `编号-任务名` 的绝对路径。也可用 `ASPEN_TASK_ROOT` 指定任务根；`--task-root` 优先。未提供时使用当前工作目录下的 `任务文件夹`（必须已存在）。
3. 在返回目录中先写 `任务要求.md`，再复制案例或启动 Aspen。文件至少包含工作区、触发语句、工艺目的、用户明确事实、待确认假设、未知项和阻塞、输入与相关文件、授权范围、验收目标和当前阶段。
4. 后续的规格、案例工作副本、日志、`.his`、结果和报告均写入该任务目录。原始案例保持原位只读；只复制获得允许使用的输入。

同一线程重复创建任务表达默认复用已经绑定的工作区。新线程只有在用户明确给出已有目录名或绝对路径并要求继续时才复用；不得按相似任务名猜测。若任务在已有工作中途才触发，不自动搬动、删除或重命名原有外部文件。缺少案例、关键工艺字段或运行授权时，保留任务目录和要求文档，停在离线准备阶段。

## 新建流程

1. 在当前任务目录形成 `process_spec.json`，不启动 Aspen。
2. 用 Skill 的实际安装目录作为 $skillRoot 后运行 `python -B "$skillRoot/scripts/flowsheet_spec.py" validate process_spec.json`。
3. 向用户展示模块、流股、连接、目标和待确认假设。
4. 在当前任务目录的空白模板或工作副本上按计划设置物性/组分、创建模块/流股、连接端口、写入输入和 Design Spec。
5. 做输入完整性检查，执行 Reinitialize → Run2，读取同一次运行的结果、`.his` 和 Control Panel。
6. 输出 BKP/报告前，在任务目录内的独立副本上完成冷重开检查；不把离线校验或旧报告当作本次运行证据。

正式执行可直接使用项目根目录下的统一入口：

```powershell
python -B "$skillRoot/scripts/run_case_and_verify.py" `
  --workspace "D:\work\任务文件夹\001-任务名" `
  --case "D:\path\to\case.apwz" --allow-run --acceptance strict-zero
```

`strict-zero` 要求同一次运行的 `.his` 无错误、警告和温度交叉，并通过保存案例的冷重开复跑；`documented-transient` 只允许生成 `DIAGNOSTIC_ONLY` 诊断结果，不能作为交付。诊断默认只运行一次并记录 `SKIPPED_DIAGNOSTIC`，需要保存状态验证时可显式加 `--cold-reopen`，结果仍不得升级为正式 PASS。统一入口会在任务目录内保存输入快照、`latest_run.his`、`run.rep`、`readback.json`、`run_summary.json`、`run_summary.md` 和 `result.apwz`。

## 从零构建与批量分析

`process_spec.json` 通过校验后，可用统一 builder 生成并运行：

```powershell
python -B "$skillRoot/scripts/build_from_input.py" `
  --spec "process_spec.json" --workspace "D:\work\task" --allow-run
```

- 从零支持全部 25 类注册单元操作模型：COMPR、MCOMPR、PUMP、VALVE、HEATER、HEATX、MHEATX、FLASH2、FLASH3、DECANTER、SEP、SEP2、MIXER、FSPLIT、RSTOIC、RGIBBS、REQUIL、RYIELD、RPLUG、RCSTR、RADFRAC、DSTWU、DISTL、PETROFRAC、MULTIFRAC。
- `flowsheet_patch.py` 支持参数、增删模块/流股、连接/断开、检查点恢复和补丁后运行验收。
- `scenario_runner.py` 支持显式点位/全因子、独立 run-id、JSONL/CSV、失败保留和断点续跑。
- `optimizer_adapter.py` 支持一维有界搜索，目标和约束显式声明，最佳点独立复跑。
- 结果声明支持单位、比较符、期望值、容差和必需项；HeatX 原生指标使用 `report:heatx:<ID>:lmtd` / `report:heatx:<ID>:min-tapproach` 读取本次报告的 corrected LMTD 和内部 zone 最小温差；`derived:heatx:*` 仅是四端点近似，不能证明内部 pinch。Design-Spec 残差使用 `report:design-spec:<ID>:error`。
- 统一验收器与 `scenario_runner.py` 的结果目标容差是与期望值同单位的非负绝对量，默认 `0`：`==` 要求 `abs(actual-value) <= tolerance`，`!=` 要求 `abs(actual-value) > tolerance`；`>=`、`>` 分别要求 `actual >= value-tolerance`、`actual > value-tolerance`，`<=`、`<` 分别要求 `actual <= value+tolerance`、`actual < value+tolerance`。非严格比较含调整后的边界，严格比较不含。
- builder 和 patch 的 `--allow-run` 走独立正式运行 worker；可通过 `--hard-timeout <秒>` 设置总时限。patch 的 COM 修改会话不在硬超时范围，以便完成检查点恢复。

未授权运行只得到 `BUILT`，不能当作已收敛或已交付结果。

## 后续修改

把修改描述成有范围的补丁：

- 参数：变量名、旧值（如果已知）、新值和单位；
- 拓扑：要添加/删除/连接的模块、流股和端口；
- 目标：要保持或重新求解的纯度、回收率、负荷、能耗或压力约束；
- 输出：需要比较的前后指标。

参数修改只重跑受影响案例；拓扑修改先更新规格并重新检查连接和输入完整性。每次修改都在副本上执行，报告变更列表和前后差异。

## 不确定性处理

如果找不到模块端口、节点路径、组分名称、反应参数或单位映射，暂停该项并说明缺口。不要从另一个案例猜路径，也不要把“运行结束”写成“收敛通过”。
