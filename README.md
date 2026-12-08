# Aspen Plus Automation

**面向 Aspen Plus V15 的严格流程自动化、收敛自愈与工程交付工具链**
**Strict flowsheet automation, convergence repair, and engineering delivery for Aspen Plus V15**

[![CI](https://github.com/myklovenyzforever/aspen-plus-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/myklovenyzforever/aspen-plus-automation/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%3E%3D3.10-blue.svg)](pyproject.toml)

> 独立开源项目，与 AspenTech 无隶属、赞助或背书关系。Aspen Plus 为独立授权的专有软件；本项目不分发 Aspen 软件、数据库、激活材料或课程案例二进制。

## 项目定位 / What it does

把自然语言工艺目标转换为可校验的 `process_spec.json`，生成纯文本 Aspen INP，通过唯一 COM 连接层运行，并按同次运行结果、冷重开和严格零残留判据验收。离线知识库、工程提取、TEA/LCA/Exergy/Pinch 与原生公式 XLSX 交付构成完整链路。

The project turns an engineering target into a validated process specification, native text INP, licensed COM execution, same-run evidence, cold-reopen verification, and auditable engineering deliverables. Offline build, verification, installation, and tests require only the Python standard library.

## 核心特性 / Highlights

- **25 类受支持 Aspen Plus 单元操作模型**，与核心 Python 架构模块分开展示。
- **离线 ChemKB**：确定性知识 bundle、物性推荐、advisory；不访问网络。
- **事务级收敛自愈**：tear/recycle、错误分类、补丁规划、失败隔离、候选复核。
- **双币种 7 表 328 公式**：零第三方依赖的 TEA/LCA/Exergy/Pinch 与 XLSX 原生公式。
- **双模式 RPLUG**：可选本地 Golden BKP；无该文件时 `auto` 自动回退原生纯文本 INP。
- **V15 strict-zero**：`NextIncomplete=0`、冷重开、流股/模块判据和证据链；结论不外推到 V14。
- **净室发布**：无课程 `.bkp`、Aspen 案例、历史文件、凭据或本机路径。

## 架构流水线 / Pipeline

```text
Natural language / process spec
        │
        ▼
ChemKB advisory ──► strict validation ──► transactional build plan
                                              │
                                    ┌─────────┴─────────┐
                                    │                   │
                              native INP         optional local BKP
                                    │                   │
                                    └─────────┬─────────┘
                                              ▼
                                   licensed COM connection
                                              │
                                  run ──► evidence ──► reconcile
                                              │
                                   self-heal / candidate recheck
                                              │
                                              ▼
                           strict-zero + cold reopen acceptance
                                              │
                                              ▼
                     extractor ─► balance / LCA / Exergy / Pinch
                                              │
                                              ▼
                       TEA + 7-sheet / 328-formula XLSX delivery
```

## 25 类受支持单元操作模型 / 25 Supported Aspen Plus Unit Operation Block Models

严格对应 `block_registry.py` 的 `ALLOWED_BLOCK_TYPES` 与 `engineering_extractor.py` 的 `BLOCK_TYPES`。

| # | Aspen Plus model | Purpose / 用途 |
|---:|---|---|
| 1 | `COMPR` | 单级压缩机/透平 |
| 2 | `MCOMPR` | 多级压缩机与级间冷却 |
| 3 | `PUMP` | 泵与液力透平 |
| 4 | `VALVE` | 节流阀与压降 |
| 5 | `HEATER` | 加热/冷却/相态规定 |
| 6 | `HEATX` | 两股流换热器 |
| 7 | `MHEATX` | 多流股换热器 |
| 8 | `FLASH2` | 两相闪蒸 |
| 9 | `FLASH3` | 三相闪蒸 |
| 10 | `DECANTER` | 液液分相 |
| 11 | `SEP` | 组分分离器 |
| 12 | `SEP2` | 双出口组分分离器 |
| 13 | `MIXER` | 物流混合 |
| 14 | `FSPLIT` | 流股分割 |
| 15 | `RSTOIC` | 化学计量反应器 |
| 16 | `RGIBBS` | 平衡反应器 |
| 17 | `REQUIL` | 规定反应平衡 |
| 18 | `RYIELD` | 收率反应器 |
| 19 | `RPLUG` | 平推流反应器 |
| 20 | `RCSTR` | 全混流反应器 |
| 21 | `RADFRAC` | 严格精馏/吸收塔 |
| 22 | `DSTWU` | 简短法精馏 |
| 23 | `DISTL` | 严格简短法精馏 |
| 24 | `PETROFRAC` | 石油炼制严格塔 |
| 25 | `MULTIFRAC` | 多塔严格流程 |

## 核心 Python 架构模块 / Core Python architecture

仅列仓库中真实存在的模块。子进程监督与硬超时位于 `aspen_connection`，不存在独立 supervisor 模块。

| Module | Responsibility / 职责 |
|---|---|
| `aspen_connection` | 唯一 COM 连接、生命周期、进程监督、硬超时、V14/V15 差异 |
| `aspen_plus_bridge` | 连接层与工作区桥接 |
| `spec_types` | 强类型规格与单位数据 |
| `flowsheet_spec` | 严格规格校验与构建计划 |
| `chem_kb` | 离线知识推荐与 advisory |
| `block_registry` | 25 类块/参数能力注册 |
| `inp_lint` | 原生 INP 静态规则 |
| `flowsheet_builder` | 事务级 INP/BKP 构建 |
| `rplug_com` | 可选 Golden 与原生 RPLUG 双模式 |
| `flowsheet_patch` | 有序补丁、连接与读回 |
| `run_case_and_verify` | 同次运行与严格验收 |
| `run_evidence` | 证据记录与完整性 |
| `workspace_contract` | 工作副本与输出边界 |
| `error_taxonomy` | 收敛/执行错误分类 |
| `repair_planner` | 可审计修复规划 |
| `self_heal` | 有界自愈与失败隔离 |
| `scenario_runner` | 串行场景、预算、检查点 |
| `optimizer_adapter` | 有界搜索与候选复核 |
| `engineering_extractor` | 报告/INP 工程快照提取 |
| `balance_engine` | 物料、元素与焓平衡 |
| `lca_engine` | cradle-to-gate LCA 与 Scope 1/2/3 |
| `thermo_analysis` | Exergy 与 Pinch/GCC |
| `tea_engine` | TEA、双币种与动态现金流 |
| `tea_lca_schema` | TEA/LCA 配置契约 |
| `xlsx_writer` | 7 表 328 公式原生 XLSX |
| `deliver_tea_lca` | 工程交付编排 |
| `create_task_workspace` | 任务工作副本创建 |
| `build_from_input` | 规格到运行 CLI |
| `build_styrene_column` | 文本建塔辅助工具 |

## 快速开始 / Quick start

```powershell
git clone https://github.com/myklovenyzforever/aspen-plus-automation.git
cd aspen-plus-automation
python -B scripts/repo_lint.py
python -B -m unittest discover -s scripts/tests -p "test_*.py"
python -B scripts/build_aspen_agent_plugin.py --version 2.0.0 --exclude-golden-bkp --zip aspen-plus-automation-v2.0.0.zip
python -B packaging/verify_package.py --package dist/aspen-plus-automation-v2.0.0.zip --expected-version 2.0.0
python -B -m unittest discover -s dist/aspen-plus-automation/tests
```

## CLI 示例 / CLI

```powershell
python -B scripts/aspen-plus-automation/scripts/chem_kb.py recommend-props --components MEOH,DME,H2O --temp-c 25,260 --pres-bar 1.2,15.5
python -B scripts/aspen-plus-automation/scripts/flowsheet_spec.py validate examples/dme_methanol_dehydration/process_spec.json
python -B scripts/aspen-plus-automation/scripts/inp_lint.py examples/dme_methanol_dehydration/build.inp
python -B scripts/aspen-plus-automation/scripts/build_from_input.py --spec examples/dme_methanol_dehydration/process_spec.json --workspace <existing-workspace> --allow-run
```

真实运行需要 Windows、独立安装并授权的 Aspen Plus V15 和 `pywin32`。所有案例操作只修改授权工作副本。

## 甲醇气相脱水制二甲醚真机验收基准 / Verified V15 DME Benchmark

脱敏示例位于 [`examples/dme_methanol_dehydration/`](examples/dme_methanol_dehydration/)。工艺：MEOH/DME/H2O、PSRK、FEHE、平衡反应器、两塔 RadFrac、Wegstein 甲醇循环。

| Acceptance item | Verified result |
|---|---|
| Aspen Plus | V15 / Build 609, Windows |
| Run status | `PASS`, `COMPLETED` |
| Cold reopen | `PASS`, `next_incomplete=0` |
| DME product purity | ≥ 0.998 mole fraction |
| DME product flow | ≥ 48.5 kmol/hr |
| Waste water purity | ≥ 0.99 mole fraction |
| FEHE cold outlet | liquid, ≤ 398.65 K |
| FEHE hot outlet | vapor, ≥ 0.999999 vapor fraction |
| CAPEX | 3,480,504.92 USD |
| NPV @ 8% | -752,464.95 USD |
| LCOP | 721.33 USD/t (5,193.59 CNY/t at 7.2) |
| Net emissions | 22,735.77 tCO2e/year |
| Exergy efficiency | 94.4444% |
| XLSX | 7 sheets, 328 native formulas |

这些是历史真机验收基准，不构成其他版本、物性包或工艺上的收敛保证。

## 五宿主安装 / Install

### A. 从 Release 下载 / From Release assets

将 `install_aspen_agent_plugin.py` 与 `aspen-plus-automation-v2.0.0.zip` 放在同一目录：

```powershell
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host antigravity --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host agents --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host codex --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host claude --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host kimi --expected-version 2.0.0
```

### B. 从克隆源码构建并安装 / Build from source

```powershell
python -B scripts/build_aspen_agent_plugin.py --version 2.0.0 --exclude-golden-bkp --zip dist/aspen-plus-automation-v2.0.0.zip
python -B packaging/install_aspen_agent_plugin.py --zip dist/aspen-plus-automation-v2.0.0.zip --host <host> --expected-version 2.0.0
```

`antigravity` 与 `agents` 使用 `.agents/skills/`；其余宿主分别使用 `.codex`、`.claude`、`.kimi-code`。支持 `--target`、`--dry-run`、`--force`。

## 可选 Golden BKP / Optional golden template

公开包**不包含** `Optimization-Example-1.bkp`。如需严格 Golden 后端，请自行提供合法授权模板并设置 `rplug_backend: "golden_bkp"`，或把同名文件放到本地资产目录供 `auto` 发现。显式 Golden 模式在文件缺失时给出清晰错误；`auto` 在文件缺失时生成合法原生 INP。

## 许可证与边界 / License

[MIT License](LICENSE)。第三方架构参考与 `pywin32` 外部依赖说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。离线测试通过不代表 Aspen 实机兼容、收敛或工程决策有效性。
