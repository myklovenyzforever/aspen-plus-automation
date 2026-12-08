# Aspen Plus Automation v2.0.0 · 便携 Skill

本包根目录即 `aspen-plus-automation` Skill 根。构建、验证、安装和离线测试仅使用 Python 标准库，不访问网络、不启动 Aspen。

## v2.0.0 能力

- **25 类 Aspen Plus 单元操作模型**：严格对应 `block_registry.py` 与 `engineering_extractor.py`。
- **离线 ChemKB**：确定性知识 bundle、物性推荐和工程 advisory。
- **事务级收敛自愈**：显式 tear/recycle、错误分类、补丁规划、失败隔离与复核。
- **双币种 7 表 328 公式**：零第三方依赖的 TEA/LCA/Exergy/Pinch 及 XLSX 原生公式交付。
- **双模式 RPLUG**：本地可选 Golden BKP；公开包默认无 `.bkp`，`auto` 自动使用纯文本 INP。
- **V15 strict-zero**：严格结果判据、冷重开和 `next_incomplete=0` 验证；不向 V14 或任意模型外推。

## 目录与 manifest

`SKILL.md`、`agents/`、`scripts/`、`references/`、`assets/`、`examples/`、`tests/`、`manifest.json`、`verify_package.py`、许可证与第三方声明。Manifest 记录严格 SemVer 版本、入口、逐入口依赖和每个文件的 SHA-256。

`golden_rplug_bkp_bundled` 明确声明是否包含可选 Golden BKP。公开构建使用 `--exclude-golden-bkp`；校验器和安装器按 manifest 严格检查版本、声明、文件与依赖闭包的一致性。任何其他 `.bkp`、`.apw/.apwz`、`.his`、`.rep` 和缓存仍被禁止。

## 包内验证

在本包根目录运行：

```powershell
python -B verify_package.py . --expected-version 2.0.0
python -B -m unittest discover -s tests -v
```

源码构建命令见开源仓库顶层 `README.md`；构建器与打包脚本不属于便携 Skill 包。

## 安装

### A. Release ZIP

将 `install_aspen_agent_plugin.py` 与 `aspen-plus-automation-v2.0.0.zip` 放在同一目录：

```powershell
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host antigravity --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host agents --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host codex --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host claude --expected-version 2.0.0
python -B .\install_aspen_agent_plugin.py --zip .\aspen-plus-automation-v2.0.0.zip --host kimi --expected-version 2.0.0
```

### B. 从克隆源码构建后安装

在开源仓库根目录按顶层 `README.md` 的构建命令生成 Release ZIP，再使用仓库中的安装器安装。构建脚本不属于便携 Skill 包。

`antigravity` 与 `agents` 安装到 `.agents/skills/aspen-plus-automation`；`codex`、`claude`、`kimi` 分别使用 `.codex`、`.claude`、`.kimi-code`。支持 `--target`、`--dry-run`、`--force`。

## 包内示例与验证

`examples/heater_process_spec.json` 用于离线规格校验；
`examples/dme_methanol_dehydration/` 提供甲醇气相脱水制二甲醚的脱敏规格与经济/LCA 配置。完整 INP 和 XLSX 展示集位于开源仓库顶层 `examples/dme_methanol_dehydration/`。

```powershell
python -B verify_package.py . --expected-version 2.0.0
python -B -m unittest discover -s tests -v
python -B scripts/flowsheet_spec.py validate examples/heater_process_spec.json
python -B scripts/flowsheet_spec.py validate examples/dme_methanol_dehydration/process_spec.json
python -B scripts/build_from_input.py --spec examples/dme_methanol_dehydration/process_spec.json --workspace <existing-workspace> --allow-run
```

真实运行需 Windows、独立授权的 Aspen Plus 和 `pywin32`。离线检查不证明实机兼容性、流程收敛或工程结果有效。详见 `THIRD_PARTY_NOTICES.md`。
