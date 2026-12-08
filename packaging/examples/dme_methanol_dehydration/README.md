# 甲醇气相脱水制二甲醚 / Methanol dehydration to DME

脱敏教学示例：MEOH/DME/H2O，PSRK；进料混合、泵、FEHE、预热、平衡反应器、冷却、两塔分离与甲醇循环。附带规格和经济/LCA 输入，可作为 V15 全链路验收的复现起点。

- 真实运行需 Windows、独立授权的 Aspen Plus V15 与 `pywin32`。
- 本目录不含 Aspen 二进制、运行历史或报告；完整展示集见开源仓库 `examples/dme_methanol_dehydration/`。
- 历史真机验收：主结果 `PASS`；冷重开 `PASS`、`next_incomplete=0`；6 项流股判据全部通过。
- DME 产品摩尔分数 ≥ 0.998，DME 流量 ≥ 48.5 kmol/hr；废水水摩尔分数 ≥ 0.99。
- 筛选级经济结果：CAPEX 3,480,504.92 USD，NPV -752,464.95 USD，LCOP 721.33 USD/t；汇率 USD/CNY=7.2。
- 完整展示工作簿含 7 张工作表、328 个原生公式；缓存值用于离线查看，打开时全量重算。

在已安装或解压的 Skill 包根目录运行：

```powershell
python -B scripts/flowsheet_spec.py validate examples/dme_methanol_dehydration/process_spec.json
python -B scripts/build_from_input.py --spec examples/dme_methanol_dehydration/process_spec.json --workspace <existing-workspace> --allow-run
```

The example is sanitized teaching material, not a guarantee of convergence on other Aspen versions or property packages.
