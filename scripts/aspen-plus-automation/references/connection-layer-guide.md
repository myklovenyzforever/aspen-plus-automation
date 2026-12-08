# Aspen Plus 连接方式与统一连接层详解

更新：2026-10-24。本文件是连接层的完整使用手册与选型依据：当前采用的连接方式、能实现的全部功能、优点与诚实的缺点清单，以及每种备选方式的适用性。方式全景调研与历史实测状态见同目录 [agent-connection-methods.md](agent-connection-methods.md)；本文件更偏"怎么用、为什么、边界在哪"。

## 1. 本机环境事实（一切结论的前提，全部实测）

| 事实 | 值 | 影响 |
|---|---|---|
| Aspen 版本 | 中文 V15.0，COM 内部版本 41.0 | 历史记录；目标机器需实测 |
| 许可证 | 需用户本机具备合法授权的 Aspen Plus 许可证 | 许可证检出异常在 COM 层通常表现为 DISPATCH 或 OPEN 阶段失败 |
| COM 注册 | `Apwn.Document` → `aspenplus.exe -Automation`（进程外） | 见 agent-connection-methods.md 第 5 节的 ProgID 全家福实测 |
| Python | 3.15.1 + pywin32 | 3.15 默认 UTF-8，中文 Windows 控制台输出 GBK：subprocess 必须字节捕获+多编码解码（统一层已处理） |
| MATLAB / Excel / gh | 均未安装 | 对应路线无法实测 |
| 已踩过的本地化坑 | tasklist 表头是中文"映像名称" | 进程解析必须按列位置（历史 bug 已修复+回归测试） |

## 2. 全部连接方式一览（功能 / 优点 / 缺点 / 本机状态）

### 2.1 ✅ 当前采用：Python + pywin32 动态 Dispatch，经统一连接层 `aspen_connection.py`

这是 COM 全能力路线，能力上限 = Aspen ActiveX Automation Server 的全部接口。**项目规定任何新脚本不得绕过统一层直接 `Dispatch`。**

**能实现的功能**（全部在本机实测通过）：

- 生命周期：打开（`.inp`/`.apwz`/`.bkp`/`.apw` 后缀感知分发）、保存另存（`SaveAs2`）、导出报告/输入文件/BKP（`Export 2/4/1`）、关闭（级联）
- 输入编辑：任意树节点读写（写后强制读回验证）、组成叶节点写入
- 运行控制：重初始化（V14/V15 双拼写）、同步运行（`Run2(False)`）、运行状态轮询、超时强制停止（`Engine.Stop`）
- 结果读取：任意输出节点、流股/模块枚举、组分摩尔流、运行状态码（UOSSTAT 等 7 项）
- 拓扑操作：`\Data\Blocks`/`\Data\Streams` 集合 `Elements.Add("名称!类型")` 创建模块/流股（实测：`Add('TESTBLK!RPlug')` 成功，`NextIncomplete` 正确变 1）
- 无头运行：`Visible=False` + `SuppressDialogs=True`（V15 缺后者会弹模态框卡死调用进程）
- 进程治理：Dispatch 瞬时失败重试、残留进程检测与强杀（编码容错）
- 诊断：离线环境体检（注册表/安装目录/残留进程，不启动 Aspen）、实机端到端连接证明

**优点**：

1. **单一事实源**：连接、运行验证与工程提取均统一经过 `aspen_connection.py`，bug 修一处全局生效。
2. **版本可移植**：V14/V15 的全部已知差异（Reinit 拼写、集合基索引、NextIncomplete 返回形态、.bkp 打开方式）封装在纯函数助手里，调用方零感知。
3. **证据化**：写入必读回、运行必有状态码+`.his` 扫描+冷重开复跑（交付档 strict-zero），不产生"看起来成功了"的假象。
4. **防卡死**：同步运行+超时停止+弹窗抑制三重保险，agent 长任务不会被模态框挂起。
5. **可测试**：35 项单元测试全部用 fake COM 对象，零 Aspen 依赖，0.3 秒跑完；`app=` 注入让上层（bridge/run_case）的测试同样不碰 Aspen。
6. **退出码体系**：0/10/20/30/40/50/51/99 稳定可脚本化，与旧探针一致。
7. **离线诊断**：`diagnose` 不启动 Aspen，新机器/新会话第一步成本为零。

**缺点与已知局限**（诚实清单，接手者必读）：

1. **仅 Windows、历史验证来自原机器 V15**：V14 代码路径保留但无 V14 机器回归；换机器/换版本必须先跑 `diagnose` + `connect-check`。
2. **COM 线程亲和未强制**：`ensure_com_initialized` 按线程计数，但 `AspenConnection` 不锁定创建线程——跨线程使用同一会话属未定义行为（当前所有入口都是单线程 CLI，未触发）。
3. **并发会话无治理**：多个会话会拉起多个 AspenPlus.exe；`cleanup` 无差别杀掉**所有** AspenPlus.exe，可能误杀用户手工打开的 GUI——这是有意的设计边界（agent 场景优先保干净），多人共用机器时需注意。
4. **UOSSTAT 判据来自 n=2 受控实验**：语义未对照官方枚举文档，正式判错仍以 `.his` 扫描为准（实验记录见 SKILL.md 第 5 节（严格运行与验收）与调研报告）。
5. **`IsRunning` 不可读时按完成处理是约定**：依据是 `Run2(False)` 同步语义与交付运行器惯例，非引擎层证明。
6. **cleanup 只覆盖 AspenPlus.exe**：HybridModel 服务等不碰（有意）；Apwn.Archive 等文件级对象若未来引入且泄漏进程，需扩展名单。
7. **Python 3.15 + pywin32 组合较新**：边缘问题未知；comtypes 备选绑定已实测可用但未引入。

### 2.2 备选与未采用方式（每条：能做什么 / 优点 / 缺点 / 何时考虑）

| 方式 | 能实现的功能 | 优点 | 缺点 | 本机状态 | 何时考虑 |
|---|---|---|---|---|---|
| A2 EnsureDispatch 早绑定 | 与 A1 完全相同的 COM 全集 | 调用略快；IDE 有方法补全 | gencache 缓存易损坏（删 gen_py 才能救）；锁死类型库版本，V14/V15 切换即坏 | ✅ 实测可用，未采用 | 永不（除非出现可证明的性能瓶颈） |
| A3 comtypes | 与 A1 相同的 COM 全集 | 免 pywin32 依赖；纯 Python | Python 3.15 有官方兼容警告；lazybind 属性需手动解包；社区小 | ✅ 实测可用（pip 已装） | 仅当 pywin32 在某环境不可用时 |
| A4 MATLAB actxserver | COM 全集 + MATLAB 优化工具箱联动 | 优化算法生态强 | 需安装 MATLAB（本机没有，国内获取难）；版本化 ProgID 必须匹配（36/37/38/…/41） | ⛔ 未测 | 用户明确要做 MATLAB 优化循环时 |
| A5 Excel/VBA | COM 全集，办公环境内嵌 | 官方 KB 有例程；最终用户可自行改参数 | 本机无 Excel；面向人而非 agent；进程内并发差 | ⛔ 未测；VBScript 同引擎实测 ✅ | 装了 Excel 且要交付给非程序员用户时 |
| A6 .NET/PowerShell | COM 全集，强类型工程集成 | 工程软件（WPF/WinForms）原生集成 | 需 .NET 工程；PowerShell 显示层有 Variant 怪癖 | ✅ PowerShell 实测 | 宿主程序本身是 .NET 时 |
| B1 MCP 服务器 | 把 COM 子集暴露成标准 AI 助手工具（open/run/get/set/close + 建删模块流股） | 任何支持 MCP 的 agent（Claude 等）即插即用；工具粒度可控 | 现成项目底座弱（裸 CodeLibrary，无验收链）；多一层协议复杂度；单机单会话模型 | 底座 ✅，协议层未整测 | 要把本工具链暴露给**其他** agent 时——正确做法是用 aspen_connection 重写其底座 |
| B2 LLM 直接生成 .inp | 完整建模（输入语言全功能）+ 一次成型运行 | 无 COM 依赖；可完全离线构造；diff 友好 | 无交互（改一个参数也要重写文件）；语法错误只能靠运行报错发现 | ✅ 既有路线（flowsheet_spec+build_from_input） | 从零建新流程；与 A1 互补 |
| C1 命令行 `/a` | 打开案例（双击等价） | 零代码 | **常驻 GUI ~570MB 不自退**；不能改变量/读树；必须事后 cleanup | ✅ 实测（含坑） | 仅作双击行为对照验证 |
| C2 .inp/.rep/.his 文件解析 | 读结果/判错（run_evidence 既有） | 无 COM；批量后处理快 | 只能读到报告里有的东西 | ✅ 既有 | 与 B2 组合的无 COM 通道 |
| C3 Aspen Simulation Workbook | Excel 内嵌/链接案例、变量绑单元格、免编程 | 面向人的最佳体验 | 依赖 Excel（本机无）；不适合 agent | ⛔ 未测 | 面向人类用户交付时 |

## 3. 统一连接层使用手册

### 3.1 CLI（任意工作目录，均支持 `--json`）

```powershell
# 离线体检（不启动 Aspen）：新机器/新会话第一步
python -B "$skillRoot/scripts/aspen_connection.py" diagnose

# 实机端到端证明：dispatch→身份识别→开案例→树读→枚举→(重初始化+运行+状态码)
python -B "$skillRoot/scripts/aspen_connection.py" connect-check --case 案例路径 --run

# 全局清理 AspenPlus.exe（仅在用户授权清理且已保存其他会话时运行）
python -B "$skillRoot/scripts/aspen_connection.py" cleanup
```

退出码：0 成功 / 10 Dispatch 失败 / 20 打开失败 / 30 树读取失败 / 40 运行失败 / 50 pywin32 缺失 / 51 COM 初始化失败 / 99 未知。

### 3.2 库 API（写新脚本时）

```python
import sys
from pathlib import Path
skill_root = Path.home() / ".agents" / "skills" / "aspen-plus-automation"
sys.path.insert(0, str(skill_root / "scripts"))
from aspen_connection import AspenConnection

with AspenConnection() as conn:           # 上下文管理器自动清理
    conn.open(case_path)                  # 后缀感知打开
    conn.reinitialize()                   # -> "Reinit"/"Reinitialize"/None
    result = conn.run(timeout=300)        # -> {status, elapsed_seconds, timed_out, run_status{uosstat,...}}
    value, unit = conn.get(r"\Data\Streams\FEED\Output\RES_TEMP")
    conn.set(r"\Data\Streams\FEED\Input\TEMP\MIXED", 50.0)   # 写后强制读回
    conn.list_streams(); conn.list_blocks()
    conn.save_as(out_path); conn.export(rep_path, kind=2)    # 2=rep 4=inp 1=bkp
```

`AspenConnection` 方法表：

| 方法 | 功能 | 备注 |
|---|---|---|
| `connect(retries, backoff_seconds)` | CoInitialize→Dispatch(重试)→隐藏 UI→识别身份 | `app=` 注入供测试；注入的 app 不会被 Quit |
| `open(path, init_visible=False)` | 后缀感知打开 | `.bkp`/`.apw`→`InitFromArchive2`；其余→`InitFromFile2` |
| `reinitialize()` | 双拼写重初始化 | 返回实际调用的方法名；调用异常向上传播 |
| `run(timeout)` | 同步运行+轮询+超时停止 | 结果含 `run_status` 状态码字典 |
| `get(path)` / `set(path, value)` | 节点读 / 写+读回验证 | 失败抛 `AspenConnectionError`（TREE_READ_FAILED 等） |
| `list_children/list_streams/list_blocks` | 双基集合枚举 | 按名去重 |
| `save_as(path)` / `export(path, kind)` | 另存 apwz / 导出 | 交付规范见 SKILL 第 7 节 |
| `close(timeout, poll_seconds)` | Close→必要时 Quit，并有界确认 owned PID 退出 | 返回 `CLOSED` 或 `CLOSE_PENDING` 及 `pending_pids`；injected app 不扫描、不 Quit |

真实 `connect()` 在 Dispatch 前记录 PID 基线，并在 Dispatch 后固定本次新增 owned 集合。关闭只等待该集合，不把其他既有或随后出现的 Aspen GUI 当作 owned；`quit_app` 仍保留原来的方法名返回和直接调用行为。COM Close/Quit 调用本身仍是同步调用，有界等待从调用返回后开始，不承诺中断阻塞中的 COM 调用。

裸 app 可用 `close_owned_app(app, owned_pids, ...)` 明确 opt-in 归属关闭确认；旧公共库也可用 `connect_aspen_owned(...)` 取得 owned 集合后传给 `close_aspen(..., owned_pids=...)`。没有归属信息的 `close_aspen` 只报告 `CLOSE_PENDING`、`verified=False` 和“调用已返回/进程退出未验证”，不能把 Close 返回等同于进程已退出。

纯函数助手（操作裸 `app` 对象，fake 友好）：`open_case`、`reinitialize`、`hide_ui`、`normalize_next_incomplete`、`next_incomplete`、`run_status_codes`、`iter_element_names`、`run_sync`、`quit_app`、`close_owned_app`、`dispatch_document`、`ensure_com_initialized`/`co_uninitialize_all`、`com_registration`、`aspen_install_dirs`、`leftover_aspen_processes`/`terminate_leftover_processes`、`diagnose_report`。

### 3.3 已接入统一层的入口

- `aspen_plus_bridge.py`——通用 CLI（--open/--set/--run/--get/--save/--streams/--demo）
- `run_case_and_verify.py`——交付运行器（复制到工作区→Reinit→Run2→.his/报告/读回/run_summary→冷重开复跑；strict-zero / documented-transient 两档）
- `build_from_input.py`——从流程规格执行离线构建并按授权运行。
- `flowsheet_patch.py`——有序补丁、连接/断开、检查点恢复与补丁后验收。

### 3.4 验证与测试

- 连接层单测：`python -m unittest scripts.tests.test_aspen_connection`（fake COM，不启动 Aspen；其中本机注册/安装目录断言属于环境检查）。
- 全量离线门禁：`python -B -m unittest discover -s scripts/tests -p "test_*.py"`。所有测试必须通过；新增失败先按回归处理，不使用历史失败清单豁免。
- 实测底账：2026-10-23 V15 冒烟 28/28；2026-10-24 连接层全套实机验证；2026-10-25 新增 builder/patch/scenario/高级模型实机验收，包括 Heater、RStoic/Flash、Design-Spec、HeatX 原生 corrected LMTD 与 zone 内部最小温差、RPLUG（POWERLAW/LHHW）、RCSTR、RadFrac、Reconcile 和增量补丁。优化仅确认本次搜索最佳可行点；归属关闭路径已实测确认 owned PID 退出。
- `scripts/tests/v15_integration_driver.py` 是手工实机驱动（只写临时目录），不是默认 unittest 收集项。可选本地 Golden BKP 需由用户自行提供合法授权模板；公开包不包含该二进制。

## 4. 故障排查速查

| 症状 | 首查 | 动作 |
|---|---|---|
| Dispatch 报"服务器执行失败" | 瞬时 COM 启动失败 | 统一层自动重试 2 次；仍失败先 `diagnose` 并保留归属进程信息，只有明确授权才 `cleanup` |
| 打开 .bkp 后文件变小 | 被绕过统一层用了 InitFromFile2 | 永远走 `open_case`；受损文件从源头恢复 |
| 运行挂死 | 模态弹框或长收敛 | 确认 `hide_ui`；正式 CLI 用独立 worker 的 `--hard-timeout`，只清理归属进程。库层同步 `run(timeout=...)` 的轮询不是硬中断 |
| cleanup 报"无残留"但桌面有 Aspen 窗口 | tasklist 输出解析 | 2026-10-24 已修（列位置解析）；复现则检查 `_parse_tasklist_csv` |
| Run2 后结果可疑 | .his 未看 | 正式判错以 `run_evidence.summarize_history` 扫描为准；状态码仅快速信号 |
| connect-check 全 PASS 但数值不对 | 物性/输入问题 | 连接层无责；查案例本身与读回路径 |
