# Aspen Plus 诊断与工程提取入口

新案例优先使用包内统一连接层和同次运行证据。所有实机操作均在用户授权的任务目录中执行，并使用该目录内的工作副本；输出路径也设在任务目录内。

| 入口 | 用途 |
|---|---|
| `scripts/aspen_connection.py` | `diagnose`、`connect-check`、节点读写、进程归属与连接层诊断。 |
| `scripts/aspen_plus_bridge.py` | 通用 CLI 桥接：打开、设置、运行、读取、保存与流股/模块枚举。 |
| `scripts/run_case_and_verify.py` | 同次运行、状态码、历史扫描、读回、冷重开与严格验收。 |
| `scripts/engineering_extractor.py` | 从原生报告/INP 或 COM 树提取工程快照、设备指标与结果字段。 |
| `scripts/inp_lint.py` | 对原生 INP 执行静态规则检查，不启动 Aspen。 |

打开脚本的 `--help` 核对参数。节点路径和单位应以当前流程的实际 Tree 与同次运行证据为准；不要使用未随包分发的私有节点别名配置。
