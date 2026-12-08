---
name: aspen-plus-automation
description: Use when a user describes an Aspen Plus process in natural language, asks to create or modify a flowsheet, run a V15/V14 case, inspect results, or turn an engineering target into a reusable BKP and human-readable report. Applies to COM automation through Apwn.Document, stream/block/component/property setup, reactions, columns, HeatX integration, convergence, incremental changes, and controlled batch studies.
---

# Aspen Plus 自动化

## 1. 核心约定

- 所有 COM 操作只经 `scripts/aspen_connection.py`；不得自行 `win32com.client.Dispatch("Apwn.Document")`。
- 原始案例、基准模型和参考资料只读；只修改已授权任务目录内的工作副本。
- `NextIncomplete=0`、文件能打开或 `Run2` 返回都不等于收敛或工程合理。结果必须来自同次运行，不能用预设转化率、分割率或隐藏 Calculator 强行制造产品。

## 2. 环境与唯一连接层

`$skillRoot` 是包含本 `SKILL.md` 的目录；所有脚本使用绝对路径，不依赖当前 cwd：

```powershell
$skillRoot = Join-Path $env:USERPROFILE ".agents\skills\aspen-plus-automation"
python -B "$skillRoot/scripts/aspen_connection.py" diagnose
```

上面是 Codex 用户级安装示例。项目级或自定义安装时使用实际加载的 Skill 目录。需要 `Windows + Aspen Plus + Python/pywin32`，新环境先运行上面的离线 `diagnose`。

```powershell
python -B "$skillRoot/scripts/aspen_connection.py" connect-check --case "$workCase" --run
```

库调用：

```python
from aspen_connection import AspenConnection

with AspenConnection() as conn:
    conn.open(case_path)
    conn.reinitialize()
    execution = conn.run(timeout=300)
    value, unit = conn.get(r"\Data\Streams\FEED\Output\RES_TEMP")
```

统一层负责 V14/V15 差异、无头运行、同步 `Run2`、状态读取和关闭。`.bkp`/`.apw` 走 `InitFromArchive2`；`.inp`/`.apwz` 走 `InitFromFile2`。

**BKP 安全**：不得用 `InitFromFile2` 打开 BKP，也不得在同一目录用 COM 打开其他 `.inp`，因为会改写该目录的 BKP。生成 BKP 后，在独立临时目录复制并验证；不得在原厂目录或含 BKP 的交付目录直接打开 INP。Aspen 实机操作串行执行。用连接层上下文或受监督入口释放本次拥有的进程。全局 `cleanup` 会终止已有 Aspen GUI，仅在用户授权清理且已保存其他会话时调用。

完整连接行为与故障排查见 [connection-layer-guide.md](references/connection-layer-guide.md)，本机连接方式实测见 [agent-connection-methods.md](references/agent-connection-methods.md)。

## 3. 任务与输入边界

仅用户明确要求“创建/新建/建立 Aspen 自动化工作流任务”时创建新任务；讨论、读取、修改或运行已有案例不触发新任务。已有线程复用其已绑定目录；新线程仅在用户明确指定已有目录并要求继续时复用。

```powershell
$taskRoot = Join-Path (Get-Location) "任务文件夹"
New-Item -ItemType Directory -Force -Path $taskRoot | Out-Null
$taskWorkspace = python -B "$skillRoot/scripts/create_task_workspace.py" --task-name "任务名" --task-root "$taskRoot"
```

创建后立即补全该目录的 `任务要求.md`：工艺目的、用户事实、工程假设、未知项、输入文件、授权范围、验收目标和当前阶段。后续变更更新同一文件。规格、工作副本、日志、`.his`、结果和报告均留在该任务目录。

将自然语言先转为 `process_spec.json`，至少包含 `name`、`property_method`、`components`、`streams`、`blocks`、`connections`，以及适用的 `reactions`、`design_specs`、`results`、`assumptions`。区分用户事实、工程假设和待确认项，再执行离线校验：

```powershell
python -B "$skillRoot/scripts/flowsheet_spec.py" validate "$specPath"
```

建模前可运行离线 ChemKB 顾问（不启动 COM）：
```powershell
python -B "$skillRoot/scripts/chem_kb.py" recommend-props --components H2O,ETHANOL --temp-c 25,100 --pres-bar 1,2
python -B "$skillRoot/scripts/flowsheet_spec.py" advise "$specPath" --json
```
Builder 会在工作区写 `engineering_advisory.json`；顾问预警只用于预检，不替代实测收敛与工程验收。

校验通过只是执行计划成立，不证明流程会收敛。详见 [natural-language-workflow.md](references/natural-language-workflow.md)。

## 4. 建模与修改顺序

1. **组分和物性**：先确定化学体系、组分数据库名、物性方法、反应和参数来源。
2. **单位和进料**：全新 INP 可显式 `IN-UNITS SI TEMP=C PRES=BAR MOLE-FLOW='KMOL/HR' MASS-FLOW='KG/HR'`。SI 默认流量可为 kmol/s、kg/s，必须显式 `MOLE-FLOW`、`MASS-FLOW` 或 per-stream 单位。移植原生片段时保留其温度、压力、动力学和报告单位，不能全局改成另一套。
3. **开环流程**：从进料逐台建立实际设备，先检查相态、压力方向、组成、压降和设备出口，不先堆完整工厂。
4. **循环与控制**：开环可用后再接 Tear、Calculator、Design-Spec 和补充/排放。循环初值不是计算结果；惰性组分必须守恒。
5. **能量与经济**：加入真实换热、压缩/泵功、制冷、蒸汽和公用工程耗量，再做运行经济或设备估算。产品价值不能直接当下游已实现产量。
6. **验证与交付**：按第 5 节验收，保留假设、适用范围、失败证据和未决项。

增量修改使用 `flowsheet_patch.py`：参数、增删模块/流股、连接/断开、写后读回和检查点恢复。Phase 3B 起支持 `set_block_property_method`、`update_column_spec`、`update_tear`、`upsert_design_spec` 四类高层语义补丁；patch JSON 或 `apply_patch(..., rollback_on_run_failure=True)` 可在正式运行不可交付时自动恢复检查点。检查点创建后立即锁定 SHA-256，恢复前验证检查点及工作副本哈希；全局 `update_tear` 按 `TEAR_METHOD` 写入方法专属 `*_MAXIT` 节点。先列出受影响路径，禁止从相似案例猜 Tree 路径；参数变化与拓扑变化采用不同复核深度。

通用 Builder 支持 25 类模块：HEATER、FLASH2、FLASH3、RSTOIC、RGIBBS、REQUIL、RYIELD、MIXER、FSPLIT、SEP、SEP2、HEATX、MHEATX、RADFRAC、DSTWU、DISTL、PETROFRAC、MULTIFRAC、RPLUG、RCSTR、PUMP、COMPR、MCOMPR、VALVE、DECANTER。DSTWU/DISTL 仅用于初步筛选，并把理论板数、回流比和进料板估计作为 RADFRAC 初值；石油规格支持显式 `pseudocomponents`、`assays` 与 `assay_blends`，PETROFRAC 支持加热炉、中段回流、侧线汽提、自由水采出与 D86 设计规定，MULTIFRAC 支持耦合多塔及 V15 原生 `PSEUDO-STREA`/`CONNECT-STRE`；流股组成支持摩尔、质量和标准液体体积基准；RADFRAC 支持 `REAC-DIST` 塔内反应精馏，动力学反应段必须由 `HOLD-UP` 完全覆盖。RPLUG 默认按 `rplug_backend="auto"` 分流：严格单模块甲醇合成黄金形状走 golden-BKP，多模块/循环/非甲醇或扩展参数走通用 `build.inp`；可用 `golden_bkp` 或 `inp` 显式切换。RGIBBS/REQUIL/RYIELD 分别用于 Gibbs 平衡、化学计量平衡与质量产率模型，RYIELD 会触发 `CONCEPTUAL_REACTOR` 预警且强制质量收率守恒。V15 原生 `.inp` 兼容规则：`REQUIL` 采用气/液双出口（`VAP`/`LIQ`）并写 `PARAM NREAC=<len(STOIC)>` 与 `STOIC ... *`；多回路使用顶层 `CONVERGENCE <id> <method>`，段内不写 `PARAM MAXIT/TOL`；`VALVE`/`RGIBBS` 的 `VALID-PHASES` 使用不超过 12 字符的 `VAP-LIQ`/`VAP-LIQ-LIQ`；`HEATX` 在 `.inp` 中直接渲染 `T-COLD=...`/`T-HOT=...`/`DUTY=...` 键值。RADFRAC 支持吸收/汽提、侧线采出、质量流量与扩展操作规格；Calculator 的 WRITE 仅允许外部 FEED 流股，严禁 WRITE `BLOCK-VAR`；需要反调设备操作参数应使用受控闭环求解器 `DESIGN-SPEC` `VARY`，并自动补齐 `DATABANKS`/`SOLVE`；`recycles` 支持多个独立撕裂回路。SEP/SEP2 仅限初步物料衡算并触发工程预警；Design-Spec、Recycle/Tear、结果目标和批量扫描仍需明确单位、边界、容差及失败语义。HeatX 用原生 corrected LMTD 与 zone 内部最小温差，不能用端点近似冒充 pinch。

```powershell
python -B "$skillRoot/scripts/build_from_input.py" --spec "$specPath" --workspace "$taskWorkspace" --allow-run --hard-timeout 900
```

## 5. 运行与验收分档

正式运行顺序为 `Reinitialize → Run2 → 同次证据 → 冷重开`。正式交付统一使用：

```powershell
python -B "$skillRoot/scripts/run_case_and_verify.py" --workspace "$taskWorkspace" --case "$casePath" --allow-run --acceptance strict-zero
```

| 用途 | 冷重开 | 结果约束 |
|---|---|---|
| `strict-zero` | 必须执行并比较数值 | 输入完整、同次 `.his` 无错误/警告/温度交叉、读回及目标通过、冷重开通过 |
| `documented-transient` | 诊断默认不执行冷重开 | 只返回 `DIAGNOSTIC_ONLY`，记录 `SKIPPED_DIAGNOSTIC`，不能写成 PASS |
| 诊断但显式加 `--cold-reopen` | 执行冷重开并保留证据 | 仍只能是 `DIAGNOSTIC_ONLY`，不能因数据干净升级为正式 PASS |

`strict-zero` 必须执行冷重开，不能通过参数跳过。诊断默认不执行冷重开，避免每次探针都重复求解；需要验证保存状态时显式请求。跳过记录不等于冷重开通过。

失败诊断与有界自愈（Phase 4）只操作独立工作副本：`error_taxonomy.py` 汇总同次 history/report/run summary，输出确定性指纹、趋势与残差；`repair_planner.py` 检索 ChemKB Top 3 规则，每次最多生成一个通过 `flowsheet_patch.validate_patch` 的语义补丁。允许的自动动作仅限 Tear 迭代帽/方法、RadFrac 外层迭代与阻尼、Design-Spec 搜索边界、明确继承立方型 EOS 的 FLASH3/DECANTER 物性覆盖，以及有循环时的 Reconcile 复核。输入翻译错误、零导数、热力学温度交叉、目标未达标等必须停止，不得篡改目标、容差、验收档位或外部进料。

```powershell
python -B "$skillRoot/scripts/error_taxonomy.py" --workspace "$taskWorkspace"
python -B "$skillRoot/scripts/repair_planner.py" --diagnosis "$diagnosisJson"
python -B "$skillRoot/scripts/build_from_input.py" --spec "$specPath" --workspace "$taskWorkspace" --allow-run --self-heal --max-heal-attempts 3
```

`self_heal.py` 将修复尝试限制为 1..3 次，源文件 SHA-256 全程锁定；`.bkp`/`.apwz` 位于 `self_heal/case_store`，运行证据位于物理隔离的子目录。每次补丁前建立哈希检查点，残差恶化或异常立即回滚，只有 `PASS` 且 `delivery_complete=True` 才提交成品；审计台账 `heal_ledger.json`/`.md` 原子落盘。未启用 `--self-heal` 时 Builder 行为保持不变。

公共 `run_evidence.py` 逐表识别普通 RadFrac 与 RateSep 的最终 `Err/Tol`，任何表缺失、失败或非有限数均拒绝。仅声明 Design-Spec 时强制要求操纵变量结果；没有 Design-Spec 的流程不强制该段。错误、警告、温度交叉和硬不收敛仍是硬门槛，不能放宽容差掩错。

每个非混合/非压力变化设备都要有压降依据。优先用实际塔内件和额定工况评级；不能全局填零、习惯性填固定值或为消警告补泵。若采用固定压降，须能追溯到评级并说明边界；固定压力剖面不等于双向压力耦合。

每次 `Run2` 后读取最新 `.his`、同次报告和读回值。`.apwz` 用 `SaveAs2` 保存；INP 从 APWZ `Export(4, ...)`，BKP 从 APWZ `Export(1, ...)`。组件结果可能无法从保存的 APWZ 恢复，必须在同次运行导出，不能用旧报告补结果。

### 5.1 通用 TEA / LCA 与七表工程交付（Phase 6B）

收敛案例可离线串联物料/能量审计、ISO 14040/14044 LCA、夹点 GCC、㶲分析和配置驱动 TEA，并输出原生公式 `.xlsx`、中文 `.md` 与机器可读 `.json`。该链路只使用 Python 标准库，不唤醒 Aspen COM：

```powershell
python -B "$skillRoot/scripts/deliver_tea_lca.py" --workspace "$taskWorkspace" --preset cepci-usd-turton
python -B "$skillRoot/scripts/deliver_tea_lca.py" --report "$reportPath" --inp "$inpPath" --config "$teaConfigJson" --output-dir "$deliveryDir"
```

- 经济预设：`cepci-usd-turton`（USD 主口径，同步 CNY）与 `cny-china-industrial`（CNY 主口径，同步 USD）。贴现率由归一化 schema 统一提供，不在表格或文本中另行硬编码。
- 配置支持 `streams` 角色与价格、`equipment_overrides`、`block_utilities`、`packaged_units`、`utility_prices`、`working_capital_rule` 和 `monte_carlo`。流动资金仅允许 `capex_fraction/value` 或 `opex_months/months` 两种显式结构。
- 25 类已注册模块均自动定径与估价；塔径优先用户覆盖、Aspen `TRAY-SIZE`/`TRAY-RATE`，再回退 Souders-Brown（80% 泛点裕度、12% 降液管面积折减、0.1 m 向上圆整、0.30 m 筛板下限，气相负荷乘 `vfrac`）。换热面积、动设备、容器、反应器和成套设备分别采用关联式；超界按 0.6 幂律外推并记录 `range_note`。
- Turton 2001 关联式严格保留 `K1+K2·log10(S)+K3·log10(S)^2` 二次对数形式，返回 2001 USD 基准价；设备行同时披露 `base_cost_usd2001`、CEPI 修正与 USD→主币种汇率修正。安装费按组件分类 `FK×FE` 累计，设备行 `installation_factor` 为加权有效值。
- 公用工程账单优先级为 Aspen 原生用量/费用、用户 `block_utilities`、按温位推断。原生 `KG/HR` 水/蒸汽与 `WATT/KW/MW` 电力分别转成 `t/h` 或 `kWh/h`，单价同步转到同单位主币种；原生单价缺失或为零时回退预设并标注 `native_usage_preset_price`。轴功正负分别计电耗或发电抵扣；冷热负荷按温位映射深冷冷媒、冷冻水、冷却水、蒸汽、导热油或燃料气。
- P2 流体焓平衡对 `COMPR/MCOMPR` 使用 `INDICATED`，对 `PUMP` 按 `BRAKE_POWER → FLUID_POWER/泵效率 → 轴功×驱动效率 → FLUID_POWER → NET_WORK_REQUIRED` 取值，严禁把含电机损失的 `ELECTRICITY` 直接当作液体控制体功；电耗、设备定径与外部轴功㶲统一使用 `ELECTRICITY/NET_WORK_REQUIRED/BRAKE` 优先的 `shaft_work_or_heat`。
- 原生公用工程 `$/J` 价格转换为 `/t` 时，优先用 `duty_W×3600/小时吨量` 求每吨焦耳数，其次用 `HEATING/COOLING VALUE×1000`；缺少热值/负荷时回退预设并标注 `native_usage_preset_price_missing_heating_value`。
- 气液两相化学㶲在缺少逐组分相数据时按正常沸点/永久气体挥发性分配汽液相，分别使用气/液标准化学㶲并只在各相内部计算混合熵；Souders-Brown 再沸器潜热优先采用水/醇/氨常用表值，其余按 `88 kJ/(kmol·K)×Tb` 估算，并披露来源。
- XLSX 固定包含 `01_总览与财务参数` 至 `07_夹点GCC与㶲损分布` 七张中文表，保留跨表/表内 `<f>` 公式、Python 缓存值和 `fullCalcOnLoad=1`；现金流逐年联动 CAPEX、OPEX、LCA 和财务参数。
- 主工作流可选钩子：`build_from_input.py --tea-lca [CONFIG_JSON]` 与 `run_case_and_verify.py --tea-lca [CONFIG_JSON]`。仅 `PASS` 且存在 `run.rep` 时输出到 `<workspace>/tea_lca/` 并写入 `summary["tea_lca"]`；不传该参数时行为保持不变。

经济结果为筛选级估算，不替代详细设备选型、ASME 强度计算或投资决策。未定价流股会在 `quality_notes` 中列为 `unpriced_streams`，不得默认为已实现产品收入。

## 6. 按需参考

| 任务 | 参考 |
|---|---|
| 连接、V14/V15 差异与诊断 | [connection-layer-guide.md](references/connection-layer-guide.md)、[agent-connection-methods.md](references/agent-connection-methods.md) |
| 任务接收、Builder、补丁、批量与交付 | [natural-language-workflow.md](references/natural-language-workflow.md) |
| 物性、组分、模块和流股连接 | [modeling-guide.md](references/modeling-guide.md) |
| 物料/能量衡算、压降与工程检查 | [engineering-modeling-basics.md](references/engineering-modeling-basics.md) |
| 物性与流程工具、循环与塔排错 | [aspen-plus-textbook-guide.md](references/aspen-plus-textbook-guide.md) |
| 历史、Reconcile、HeatX 与报告单位 | [run-verification-and-reconcile.md](references/run-verification-and-reconcile.md) |
| Calculator 原生写法 | [calculator-flowsheeting-options.md](references/calculator-flowsheeting-options.md) |
| RStoic/基础 INP | [input-file-and-rstoic.md](references/input-file-and-rstoic.md) |
| 反应器、闪蒸和 RadFrac | [reactor-flash-column-example.md](references/reactor-flash-column-example.md) |
| 动力学输入与单位 | [kinetic-reactor-input-workflow-320-322.md](references/kinetic-reactor-input-workflow-320-322.md) |
| 塔拆分外冷凝/再沸器与热集成 | [column-splitting-and-heat-integration.md](references/column-splitting-and-heat-integration.md) |
| 水/芳烃循环与脱水 | [styrene-recycle-and-dewatering.md](references/styrene-recycle-and-dewatering.md) |
| 双效塔专用流程 | [double-effect-user-workflow.md](references/double-effect-user-workflow.md)、[double-effect-distillation-and-design-spec.md](references/double-effect-distillation-and-design-spec.md) |
| 精馏案例与便携 INP | [distillation-case-library.md](references/distillation-case-library.md) |
| 树节点导出、旧案例诊断与 XLSX | [diagnostic-tools.md](references/diagnostic-tools.md) |
| 分阶段工程建模知识库 | [建模知识库索引](references/knowledge/index.md) |
| COM 变量读写与故障排查 | [variables-and-troubleshooting.md](references/variables-and-troubleshooting.md) |
| 乙苯脱氢历史动力学验证 | [li-ruijiang-rplug-kinetics-validation.md](references/li-ruijiang-rplug-kinetics-validation.md) |

## 7. 本机 V15 附注

- `Elements` 集合按 0 基处理；重新初始化优先 `Reinit`；流股组成叶节点位于 `Input\FLOW\MIXED\<comp>`。
- `PER_ERROR==0` 不是本机 V15 的干净运行判据；以最新 `.his`、运行状态和读回证据为准。
- RPLUG `NTUBE>=2`；FSPLIT 分流用 `FRAC`；温度 Design-Spec 用 `STREAM-VAR ... VARIABLE=TEMP`；`MOLE-B` 不得超过总进料；Reconcile 后须 Reinit 再运行。
- 外部 Python 调用中文 Windows 输出须按字节捕获并多编码解码；`tasklist /FO CSV` 按列位置解析。`aspenplus.exe /a` 会留下常驻 GUI 进程。
