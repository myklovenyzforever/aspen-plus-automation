# 李瑞江低水烃比乙苯脱氢 LHHW/RPlug 公开文献输入映射笔记

本笔记仅针对李瑞江等公开已发表学术论文（低水烃比乙苯脱氢反应动力学）
中的 LHHW 反应速率方程，说明其指数、吸附项与压力基准如何映射为 Aspen Plus
`REACTIONS ... GENERAL` 的 `REAC-CLASS=LHHW` 输入。论文是数据来源，不是运行指令；
若公开文献未给出必需参数（例如显式 `Keq(T)`），不得虚构出处，应使用明确标注的
二手来源、 Aspen 模板假设或重新拟合值。

## 公开文献出处 / Bibliographic Source

李瑞江，朱学栋，朱子彬，等. 低水烃比乙苯催化脱氢反应动力学 [J]. 华东理工大学学报（自然科学版），公开已发表期刊论文。本笔记仅说明公开速率方程与表列动力学参数向 Aspen Plus `LHHW` 输入格式的单位换算映射，不含原文图表或工业装置私有数据。

## Literature Model

The paper's LHHW network has five gas-phase reactions:

1. `C6H5C2H5 <=> C6H5C2H3 + H2`
2. `C6H5C2H5 -> C6H6 + C2H4`
3. `C6H5C2H5 + H2 -> C6H5CH3 + CH4`
4. `C6H5C2H3 + 2H2 -> C6H5CH3 + CH4`
5. `C6H5C2H3 + H2 -> C6H6 + C2H4`

Rates:

- `r1 = k1 * (pEB - pST*pH2/Keq) / (1 + bEB*pEB + bST*pST)^2`
- `r2 = k2 * pEB / (1 + bEB*pEB + bST*pST)^2`
- `r3 = k3 * pEB / (1 + bEB*pEB + bST*pST)^2`
- `r4 = k4 * pST*pH2 / (1 + bEB*pEB + bST*pST)^2`
- `r5 = k5 * pST*pH2 / (1 + bEB*pEB + bST*pST)^2`
- `rST = r1 - r4 - r5`, `rBN = r2 + r5`, `rTL = r3 + r4`

Reaction 4 consumes two hydrogen moles stoichiometrically, while the published
Li rate expression is first order in `pH2` (`pST*pH2`), not `pST*pH2^2`.

## Aspen LHHW Mapping

Use `REACTIONS ... GENERAL` and implement the model as `REAC-CLASS=LHHW`.
Attach the reaction set to gas-phase `RPLUG` blocks, preferably with
`TYPE=ADIABATIC`, `PHASE=V`, `CAT-PRESENT=YES`, and explicitly entered catalyst
properties.

For the Li paper, set the LHHW denominator as three adsorption terms:

- Term 1: constant `1`
- Term 2: ethylbenzene adsorption, exponent on EB = 1
- Term 3: styrene adsorption, exponent on ST = 1
- `ADSORP-POW` exponent = 2 for all five reactions

Use `PRES-UNIT="N/SQM"` and `RATE-UNITC="KMOL/KG-S"` to make pressure and
catalyst-mass units explicit. Convert literature pre-exponential factors from
`mol/(g-cat h kPa^m)` to Aspen `kmol/(kg-cat s Pa^m)` as:

`k_Aspen = k_lit / 3600 / 1000^m`

because `1 mol/g = 1 kmol/kg` and `1 kPa = 1000 Pa`.

For the Li table values this gives:

- `k1`: `4.880555556`, `E1 = 152.7 kJ/mol`, `m = 1`
- `k2`: `2.323888889`, `E2 = 181.5 kJ/mol`, `m = 1`
- `k3`: `2.666666667`, `E3 = 177.4 kJ/mol`, `m = 1`
- `k4`: `0.002527777778`, `E4 = 185.3 kJ/mol`, `m = 2`
- `k5`: `0.00125`, `E5 = 189.7 kJ/mol`, `m = 2`

Adsorption constants use the paper's `bj = bj0 exp(-Aj/(R*T))` with `p` in
kPa. For Aspen Pa basis and `ADSORP-EQTER` in the form `exp(A + B/T)`, use:

- EB: `A = ln(1.830e-7/1000) = -22.421535`, `B = 82540/8.314 = 9927.8326`
- ST: `A = ln(1.660e-5/1000) = -17.913863`, `B = 79030/8.314 = 9505.6531`

The Li paper references `Keq` in the rate law and terms list but does not
provide a visible `Keq(T)` expression in the public text inspected for this
note. Any retained reversible driving-force value must be labeled as a template
assumption or secondary-source value, not as a result from the Li paper.

## RPlug Validation Setup

For a transparent reproduction, use two adiabatic `RPLUG` blocks in series and
state explicitly that this is a simplification of the published industrial
radial-reactor model. Derive inlet temperature, pressure, feed rate, LHSV, bed
voidage, catalyst density, tube count, and tube length from cited literature or
clearly labeled engineering assumptions. Do not present private plant data as
literature values. Keep component IDs consistent across reactions, properties,
and streams.

## Validation Method

Run Aspen from a clean scratch directory. V14 may create temporary files and
may rewrite same-folder `.bkp` files when opening `.inp`; keep deliverables in
a separate folder and copy files into scratch for validation.

Before reporting:

1. Open with `InitFromFile2(path, True)`.
2. Check `Tree.FindNode(r"\Data").NextIncomplete("")`.
3. Run synchronously with `Run2(False)`.
4. Copy the newest `.his` while Aspen is still open if the files are temporary.
5. Inspect `.his` for `SEVERE`, `ERROR`, `WARNING`, and messages such as
   `SIMULATION PROGRAM CANNOT BE EXECUTED`.
6. Read component flows from
   `\Data\Streams\<sid>\Output\MOLEFLOW\MIXED\<component>`.
7. Save `.apwz`, export `.inp`, then validate the saved `.apwz` from a separate
   scratch copy.

Avoid carrying over unrelated property-analysis tables from GUI examples.
Exported `PROP-TABLE BINRY-* FLASHCURVE` sections can cause input translation
errors (`NO PROPERTIES ARE SPECIFIED FOR THIS TABLE`) when they are unrelated
to kinetic validation.

Compute validation metrics as:

- `X_EB = (F_EB,in - F_EB,out) / F_EB,in * 100`
- `S_ST = (F_ST,out - F_ST,in) / (F_EB,in - F_EB,out) * 100`

Report conversion and selectivity for each reactor and compare them only with
cited public literature values. State the two-reactor simplification explicitly;
do not publish private plant comparisons or imply exact reproduction of the
paper's radial industrial model.

For a quick sensitivity check, vary one literature variable at a time, such as
first-stage inlet temperature across `530-620 C`, while keeping the other
baseline settings fixed. Export the sweep to CSV with conversion/selectivity
columns.
