# 甲醇气相脱水制二甲醚真机验收基准 / Verified V15 DME Benchmark

脱敏全链路展示集：MEOH/DME/H2O、PSRK、FEHE、平衡反应器、两塔 RadFrac、Wegstein 甲醇循环。包含流程规格、原生 INP、经济/LCA 配置和 7 表 328 公式报告样例。

- Aspen Plus V15 / Build 609，Windows；主运行 `PASS`、`COMPLETED`。
- 冷重开 `PASS`，`next_incomplete=0`；6 项流股判据全部通过。
- DME 产品摩尔分数 ≥ 0.998，DME 流量 ≥ 48.5 kmol/hr；废水水摩尔分数 ≥ 0.99。
- FEHE 冷出口为液相且 ≤ 398.65 K；热出口为汽相且汽相分数 ≥ 0.999999。
- CAPEX 3,480,504.92 USD；NPV @ 8% 为 -752,464.95 USD；LCOP 721.33 USD/t。
- 年净排放 22,735.77 tCO2e；㶲效率 94.4444%。
- `sample_output/tea_lca_report.xlsx` 含 7 张工作表、328 个原生公式和 Python 缓存值；打开时全量重算。

在仓库根目录运行：

```powershell
python -B scripts/aspen-plus-automation/scripts/chem_kb.py recommend-props --components MEOH,DME,H2O --temp-c 25,260 --pres-bar 1.2,15.5
python -B scripts/aspen-plus-automation/scripts/flowsheet_spec.py validate examples/dme_methanol_dehydration/process_spec.json
python -B scripts/aspen-plus-automation/scripts/inp_lint.py examples/dme_methanol_dehydration/build.inp
python -B scripts/aspen-plus-automation/scripts/build_from_input.py --spec examples/dme_methanol_dehydration/process_spec.json --workspace <existing-workspace> --allow-run
```

真实运行需要 Windows、独立安装并授权的 Aspen Plus V15 和 `pywin32`。这些是历史真机验收基准，不构成其他版本、物性包或工艺上的收敛保证。样例不是 Aspen 二进制，也不包含本机路径。
