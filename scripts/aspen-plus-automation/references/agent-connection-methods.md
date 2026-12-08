# Agent 连接 Aspen Plus 的全部方式与能力矩阵

调研日期：2026-10-24。方法：公开文档、社区与学术论文检索，以及本机注册表和 V15 受控实验。公开开源参考项目均以原始链接登记于下表及 `THIRD_PARTY_NOTICES.md`。

## 0. 一句话结论

Aspen Plus 的程序化接入**只有一条官方主通道：ActiveX Automation Server（COM）**；V14/V15 没有官方原生 Python API。所有"连接方式"的差异只在三处：**宿主语言绑定**（Python/MATLAB/VBA/C#…）、**接入层形态**（直连脚本 / MCP 工具服务器 / 文件级批处理）、**能力子集**（用 COM 全集的多少）。本项目统一连接层（pywin32 动态 Dispatch on `Apwn.Document`）位于能力上限，且是唯一带 V14/V15 兼容与验收链的实现。

## 1. 官方接口事实

- 正典文档：Aspen Plus User Guide 第 38 章 "Aspen Plus ActiveX Automation Server"；AspenTech KB [000083571](https://esupport.aspentech.com/apex/S_Article?id=000083571) 给出官方 VBA 例（`CreateObject("Apwn.Document")` → `InitFromFile2`/`Run2`/`Close`/`Reinit`）。
- V14/V15 无原生 Python API：社区明确呼吁（[Jaffer Ghouse 公开信](https://www.linkedin.com/posts/jafferghouse_dear-aspen-technology-an-official-python-activity-7372330562432266240-FBqs)），官方仅有模型集成类 Python 支持（Mtell "Bring Your Own Model"），非 Aspen Plus 脚本接口。
- 本机注册表实测（V15，COM 版本 41.0）的 ProgID 全景：
  - **主自动化对象**：`Apwn.Document` / `Apwn.Document.41.0`（进程外服务器，`aspenplus.exe -Automation`）；`Apwn.Document.IP` 变体。
  - **文件级对象**：`Apwn.Archive`、`Apwn.CompoundFile`、`Apwn.InputFile`、`Apwn.HistoryFile`、`Apwn.OutputFile`、`Apwn.ReportFile`、`Apwn.SummaryFile`、`Apwn.ProblemDefinitionFile`、`Apwn.ReadOnlyComposite`、`Apwn.ReadWriteComposite`、`Apwn.Template`、`Apwn.InsertLibrary`、`Apwn.StreamLibrary`、`Apwn.UserModelLibrary`、`Apwn.FormatFile` 等。
  - **Excel 集成**：`AspenPlus.ExcelDefVarWrapper(.64).41.0`、`AspenPlusTask.AspenPlusTaskControl.41.0`。
  - **兄弟产品同构**：`AspenProperties.Document(.IP)`、Aspen Custom Modeler / Adsorption / Chromatography / Dynamics / Model Runner 的 Document+Language、HYSYS（71 项）、`Aspen.Energy.Analyzer.File`、`Aspen.COMThermo` 等。

## 2. 连接方式全景

### A 类：COM 宿主绑定（能力 = COM 全集，差异只在宿主）

| # | 方式 | 代表实现 | 说明 |
|---|---|---|---|
| A1 | Python + pywin32 动态 `Dispatch` | **本项目 `aspen_connection.py`**；edgarsmdn、beykal-lab 等教学级脚本 | 主流路线；动态绑定不锁类型库版本，V14/V15 通用 |
| A2 | Python + `EnsureDispatch` 早绑定（gencache） | [AspenPlus-Python-Interface](https://github.com/YouMayCallMeJesus/AspenPlus-Python-Interface)（4000 行 API 库，MCP 服务器复用其代码） | 调用略快；gencache 缓存易损坏且锁死类型库版本——本项目已评估并拒绝 |
| A3 | Python + comtypes | [py2aspen](https://pypi.org/project/py2aspen)（PyPI 0.3.0） | 纯 Python COM 绑定，免 pywin32；可作为 pywin32 故障时的备选绑定 |
| A4 | MATLAB `actxserver('Apwn.Document.<ver>')` | [MathWorks 集成视频](https://www.mathworks.com/videos/process-optimization-by-integrating-matlab-with-aspen-plus-1610449163103.html)、[ResearchGate 全例](https://www.researchgate.net/publication/332736398_Aspen_Plus_and_MATLAB_linking_methods) | 版本化 ProgID 后缀必须匹配安装版本（36.0/37.0/38.0/…本机 41.0）；适合 MATLAB 优化循环 |
| A5 | Excel/VBA `CreateObject("Apwn.Document")` | 官方 KB 000083571 | 与 Python COM 同一对象面；适合办公环境 |
| A6 | C#/.NET COM interop | [SafeTwin 互操作综述](https://safetwin.sk/knowledge-base/simulator-interoperability)、AspenTech 定制化指南 | 引类型库早绑定或 dynamic；工程软件集成常用 |
| A7 | 其他语言 COM 桥（Java-Jacob 等） | 无成熟公开先例 | 理论可行，不推荐 |

### B 类：Agent 原生接入层

| # | 方式 | 代表实现 | 说明 |
|---|---|---|---|
| B1 | **MCP 服务器**（Model Context Protocol） | [brack101/AspenPlus-MCP-Server](https://github.com/brack101/AspenPlus-MCP-Server)；学术论文：[ACS I&EC Research LLM Copilot](https://pubs.acs.org/iecred/article/65/31/16718/5230894/LLM-Powered-Copilot-for-Aspen-Plus-Enabling-Human)、[arXiv MCP 中间层](https://arxiv.org/pdf/2601.11650) | 把 COM 封装成标准化工具（open/run/get/set/close + 增强模式建删模块流股），供 Claude 等 AI 助手直连。底座是 A2 的 CodeLibrary。在 Agent 直连架构中，统一层已是"Agent→Python→COM"；MCP 是把该能力暴露给**其他** agent 的壳 |
| B2 | LLM 直接生成 `.inp`/规格文件 + 脚本运行 | **本项目 `flowsheet_spec.py` + `build_from_input.py`** | Agent 不经过运行时交互，离线构造输入语言文件后一次运行；输入语言建模能力完整 |

### C 类：非 COM 文件级途径

| # | 方式 | 依据 | 说明 |
|---|---|---|---|
| C1 | 命令行批处理 | 官方 User Models/Reference 手册（stand-alone engine 跑 `.inp`）；`aspenplus.exe /a case.bkp`（双击等价，本项目 SKILL 已用） | 只能"开+自动跑"；不能改变量、不能读树；结果靠 `.his`/`.rep` 解析 |
| C2 | `.inp` 文本生成 + `.rep`/`.his` 解析 | **本项目 `run_evidence.py`** | 与 C1 组合即无 COM 的完整建模通道；交互性弱（一次成型） |
| C3 | Aspen Simulation Workbook (ASW) | [ASW User Guide](https://esupport.aspentech.com/FileAttachment?id=a0g0B00000GfMY8) | Excel 内嵌/链接 case、变量绑定单元格、免编程；面向人，agent 程序化价值低 |

### D 类：边界说明（不是 agent→Aspen 的连接）

用户模型（Fortran/CAPI）、CAPE-OPEN 单元模型、Excel 单元操作模型是 **Aspen 调用外部代码**的反向集成；列出以防混淆。

## 3. 能力矩阵

| 能力 | A1-A6 (COM 直连) | B1 MCP | B2 LLM 生成 .inp | C1 命令行 | C2 文件级解析 | C3 ASW |
|---|---|---|---|---|---|---|
| 打开/保存案例 | ✅ | ✅ | ➖(直接生成) | ✅(打开即跑) | ➖ | ✅ |
| 读任意树节点值 | ✅ | ✅(节点路径) | ❌ | ❌ | ✅(限报告所列) | ✅(绑定变量) |
| 写任意输入值 | ✅ | ✅ | ✅(生成期) | ❌ | ❌ | ✅(绑定变量) |
| 运行/重初始化/停止 | ✅ | ✅ | ✅(经引擎) | ✅ | ✅(经引擎) | ✅ |
| 创建/删除模块流股 | ✅(Elements.Add，本机已实证) | ✅(同法) | ✅(文本) | ❌ | ✅(文本) | ❌ |
| 连接拓扑端口 | ✅(连接树) | ✅ | ✅(FLOWSHEET 段) | ❌ | ✅ | ❌ |
| 导出 .rep/.inp/.bkp | ✅(Export) | 部分 | ➖ | ❌ | ➖ | 部分 |
| 无头运行 | ✅(Visible/SuppressDialogs) | ✅ | ✅ | ✅ | ✅ | ❌ |
| 运行状态/错误判读 | ✅(.his+状态码) | 部分 | ✅(靠 .his) | ✅(靠 .his) | ✅ | ❌ |
| Agent 原生适配 | 经 Python 脚本 | ✅(MCP 协议原生) | ✅ | ✅(shell) | ✅ | ❌ |

注：COM 全集内的"建拓扑"指 `\Data\Blocks`（或 Streams）集合 `Elements.Add("名称!类型")`——2026-10-24 本机 V15 实证：`Add('TESTBLK!RPlug')` 建模块、`Add('TESTSTRM!MATERIAL')` 建流股、`NextIncomplete` 随之变 1（新对象缺输入），行为符合预期。

## 4. 对本项目的落点

1. 统一连接层（A1）能力上限即 COM 全集，已覆盖生命周期/读写/运行/验证/拓扑枚举；**新确认可吸收**：`Elements.Add` 拓扑创建——`flowsheet_spec` 的 builder 以后可选"COM 建模"路线而不止 `.inp` 文本路线（对增量改造已有案例尤其有用）。
2. MCP（B1）是把统一层暴露给其他 agent（Claude Desktop 等）的标准壳；若需要，用 `aspen_connection` 替换其 CodeLibrary 底座即可获得本项目全部兼容与验收能力，不新增依赖。
3. comtypes（A3）留作 pywin32 不可用时的备选绑定，当前不引入。
4. `.inp` 文件级通道（B2+C1+C2）是既有第二通道，保持。

## 5. 原机器 V15 逐项实测状态（2026-10-24）

背景：本机为中文 Aspen Plus V15.0（COM 41.0）；此处仅记录 COM 技术行为。凡与"正版文档/教程"不符处，以本节实测为准。测试卫生规范：每项测试前清场、结束再清场（`aspen_connection.py cleanup`）。

| 项 | 方式 | 实测结果 |
|---|---|---|
| A1 | Python+pywin32 动态 Dispatch（统一层） | ✅ 全套通过（open/run/读写/枚举/Elements.Add 建拓扑/SaveAs/Export/冷重开） |
| A2 | EnsureDispatch 早绑定 | ✅ 可用（gencache 可正常构建，完整跑通）；仍不采用，理由是缓存脆弱与类型库锁定，非本机不可用 |
| A3 | comtypes | ✅ 可用；注意 Python 3.15 有官方兼容警告，且 lazybind 属性需额外解包（`.Value` 返回属性对象） |
| A4 | MATLAB actxserver | ⛔ 未测——本机未安装 MATLAB |
| A5 | Excel/VBA | ⛔ 未测——本机未安装 Excel；**VBScript（与 VBA 同脚本引擎）实测 ✅**：CreateObject→InitFromFile2→Run2→读值 35.3 C→Quit 全通 |
| A6 | .NET COM interop | ✅ 以 PowerShell `New-Object -ComObject` 实测通过（完整运行+读节点）；注意 PowerShell 直接拼接 COM 属性显示为 `Variant...` 描述，取值需强类型转换，属显示层怪癖 |
| A7 | 其他语言桥 | ⛔ 无先例未测 |
| B1 | MCP 服务器 | 底座（A2 的 CodeLibrary）实测 ✅，推断可用；MCP 协议层未整测 |
| B2 | LLM 生成 .inp | ✅ 本项目既有路线 |
| C1 | 命令行 `/a` | ✅ 启动成功——但是**常驻 GUI 进程**（实测 90 秒仍存活、约 570MB，需事后 `cleanup` 清理），不是即跑即退；安装目录无独立引擎 exe（仅 AspenPlus.exe/APConSvr.exe/ConvBspfToBkp.exe 等） |
| C2 | .inp/.rep/.his 解析 | ✅ 本项目既有（run_evidence） |
| C3 | Aspen Simulation Workbook | ⛔ 未测——依赖 Excel |

**附加实测事实：**

1. 版本化 ProgID `Apwn.Document.41.0` 可用（完整运行+读回通过）。
2. `Apwn.Document.IP` 是"Aspen Plus 41.0 OLE 服务"对象而非文档对象：可 Dispatch 但 `InitFromFile2` 不可用；`Apwn.Document.IP.41.0` 无法 Dispatch。
3. 文件级 COM 家族实测：仅 `Apwn.Archive` 与 `Apwn.CompoundFile` 可实例化（暴露 `InitFromFile2()`/`Save()`）；`InputFile`/`HistoryFile`/`ReportFile`/`OutputFile` ProgID 注册但类不可创建（无效的类字符串）；`ReadOnlyComposite`/`ReadWriteComposite` 类未注册。
4. **清理工具本地化 bug（已修复）**：中文 Windows 的 `tasklist /FO CSV` 表头是本地化的（"映像名称"），按表头名解析导致清理工具假阴性——常驻 GUI 进程实际在跑却报"无残留"。2026-10-24 修复为按列位置解析并补回归测试；此前"/a 自动退出"的印象即此 bug 造成的误判，实为常驻。
5. `AspenTech.HybridModel.Desktop.Service.exe` 为 AspenTech 系统后台服务（Session 0），与单案 COM 自动化无关，进程清理工具不会触碰它。

## 6. 来源

官方：[KB 000083571 VBA 例](https://esupport.aspentech.com/apex/S_Article?id=000083571)、[Aspen Plus 12.1 User Guide](https://esupport.aspentech.com/FileAttachment?id=a0g0B00000GfLL5)、[User Models 手册（命令行引擎）](https://esupport.aspentech.com/FileAttachment?id=a0g0B00000GfNem)、[ASW User Guide](https://esupport.aspentech.com/FileAttachment?id=a0g0B00000GfMY8)、[V15 Release Notes](https://esupport.aspentech.com/FileAttachment?id=a0gUn000001ut4T)。社区：[AspenPlus-MCP-Server](https://github.com/brack101/AspenPlus-MCP-Server)、[py2aspen](https://pypi.org/project/py2aspen)、[Kitchin 组教程](https://kitchingroup.cheme.cmu.edu/blog/2013/06/14/Running-Aspen-via-Python)、[MathWorks MATLAB×Aspen](https://www.mathworks.com/videos/process-optimization-by-integrating-matlab-with-aspen-plus-1610449163103.html)、[SafeTwin .NET 互操作](https://safetwin.sk/knowledge-base/simulator-interoperability)。学术：[ACS I&EC Research Copilot](https://pubs.acs.org/iecred/article/65/31/16718/5230894/LLM-Powered-Copilot-for-Aspen-Plus-Enabling-Human)、[arXiv 2601.11650](https://arxiv.org/pdf/2601.11650)。本机实证：注册表 308 项 aspen/apwn COM 类枚举；`Elements.Add` 拓扑创建实验；UOSSTAT 状态码对照实验（见 SKILL.md 第 5 节（严格运行与验收））。
