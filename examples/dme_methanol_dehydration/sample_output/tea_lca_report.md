# Aspen Plus TEA / LCA 工程交付报告

- 状态：`SCREENING_ESTIMATE`；经济口径：`cepci-usd-turton`；主币种：`USD`，对照币种：`CNY`
- 贴现率唯一事实源：**8.00%**
- 物料/能量审计：`PASS`；LCA：`ISO 14040/14044 cradle-to-gate`；㶲状态：`COMPLETE`

## 核心技术经济指标

| 指标 | 主币种数值 | 对照币种数值 |
|---|---:|---:|
| 总 CAPEX | 3480504.9225941957 | 25059635.44267821 |
| 年付现 OPEX | 12805953.222151726 | 92202863.19949244 |
| NPV | -752464.9549070003 | -5417747.675330402 |
| LCOP | 721.3313820390757 | 5193.585950681345 |

- IRR：`0.046093408748893144`；静态回收期：`13.201575625087074` 年；动态回收期：`None` 年
- 流动资金：`348050.4922594196`；运营末年回收残值 `174025.2461297098` 与全部流动资金。

## 关键工程与经济假设披露

- 经济预设：`cepci-usd-turton`；主/副币种：`USD` / `CNY`；汇率：`{"USD_CNY": 7.2, "EUR_CNY": 7.8}`。
- CEPCI：基准 `397.0` → 目标 `797.9`；Turton 2001 基准价按 CEPCI 与 USD→主币种汇率修正。
- 场地系数 FE：`1.8`；分类安装系数 FK：`{"column": 4.05, "compressor": 2.5, "expander": 2.5, "fan": 2.5, "furnace": 2.41, "inline": 1.0, "package": 2.0, "plate": 1.7, "pump": 2.97, "shell_tube": 3.22, "vessel": 4.05}`。
- 贴现率：`8.00%`；所得税率：`25.00%`；运营年限：`15` 年；建设年限：`2` 年。
- 流动资金规则：`{"method": "capex_fraction", "value": 0.1}`；残值率：`5.00%`。
- 夹点 ΔTmin：高温侧 `10.0 K`、低温侧 `3.0 K`、阈值 `0.0 °C`。
- 物理㶲基准模式：`aspen_element_gibbs_exact`；未定价流股：`无`。

## 公用工程与碳足迹

- 年净排放：**22735.765993 tCO2e/年**；Scope 1/2/3 分别为 35.418685 / 5347.547308 / 17352.800000 t/年。
- 烟囱直排 CO2 单独披露：0.000000 kg/h，不重复计入碳平衡。
- 夹点最小加热/冷却公用工程：1629.948634 / 1590.029634 kW；加热节能潜力 40.1277%。
- 㶲效率：**94.4444%**（`0.9444443384`）；总㶲损：**786.975661 kW**；燃料㶲 / 产品㶲：20787.071169 / 19632.231679 kW。

## 设备定径依据

| 设备 | 模块 | 依据 | 定径 | 裸购费 | 安装费 |
|---|---|---|---:|---:|---:|
| E-COOL | HEATER | duty_over_u_lmtd_estimate | 73.2267 m2 | 43449.26 | 251831.89 |
| E-PREHT | HEATER | duty_over_u_lmtd_estimate | 89.4667 m2 | 46396.43 | 268913.71 |
| HX-FEHE | HEATX | aspen_exchanger_area | 1.5 m2 | 10036.26 | 58170.18 |
| MIX-FEED | MIXER | inline_piping_included_in_factors | 0 inline | 0.00 | 0.00 |
| MIX-RX | MIXER | inline_piping_included_in_factors | 0 inline | 0.00 | 0.00 |
| P-FEED | PUMP | centrifugal_pump | 3.61812 kW | 10895.15 | 58245.50 |
| R-DME | REQUIL | flash_separator_vertical_vessel | 11.0184 m3 | 70230.61 | 511981.13 |
| T-DME | RADFRAC | souders_brown_estimate | 0.3 m | 146423.08 | 949604.08 |
| T-MEOH | RADFRAC | souders_brown_estimate | 0.3 m | 142657.63 | 927779.53 |
| V-LET | VALVE | inline_piping_included_in_factors | 0 inline | 0.00 | 0.00 |

## 敏感性排序

- main_product_price：NPV 摆幅 33576107.36 USD
- feed_price：NPV 摆幅 24667001.41 USD
- thermal_utility_price：NPV 摆幅 3561052.30 USD
- carbon_price：NPV 摆幅 3498840.49 USD
- CAPEX：NPV 摆幅 1372360.87 USD
- operating_hours：NPV 摆幅 1071374.88 USD
- discount_rate：NPV 摆幅 560608.26 USD
- electricity_price：NPV 摆幅 4779.20 USD

## 数据质量与限制

- LCA schema uses component factors in kgCO2e/kmol; the requested FRESH-ME 0.68 kgCO2e/kg is represented as 0.68 × 32.05 kg/kmol ≈ 21.80 kgCO2e/kmol MEOH, with water factor zero.
- 经济结果为筛选级关联式估算，不替代详细设备选型、ASME 强度计算或项目投资决策。
- XLSX 保留原生跨表公式与 Python 缓存值；打开时按 `fullCalcOnLoad=1` 全量重算。
