"""Seven-sheet, formula-linked XLSX writer using only zipfile and ElementTree."""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
from typing import Any, Iterable, Mapping
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from tea_lca_schema import fx_rate

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
ET.register_namespace("", MAIN_NS)
ET.register_namespace("r", REL_NS)
SHEET_NAMES = ("01_总览与财务参数", "02_物料与能量守恒", "03_设备定径与CAPEX", "04_公用工程与OPEX",
               "05_动态现金流与LCOP", "06_LCA碳足迹明细", "07_夹点GCC与㶲损分布")


def _q(name: str) -> str:
    return f"{{{MAIN_NS}}}{name}"


def _col(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _ref(row: int, col: int) -> str:
    return f"{_col(col)}{row}"


def _finite(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"XLSX numeric value must be finite: {value!r}")
    return float(value)


@dataclass
class Cell:
    value: Any = None
    formula: str | None = None
    style: int = 0
    number_format: str | None = None


@dataclass
class Sheet:
    name: str
    rows: list[list[Cell]] = field(default_factory=list)
    widths: list[float] = field(default_factory=list)

    def add(self, values: Iterable[Any], *, styles: int | list[int] = 0) -> int:
        row_number = len(self.rows) + 1
        cells = []
        for index, value in enumerate(values):
            if isinstance(value, Cell):
                cells.append(value)
            else:
                style = styles[index] if isinstance(styles, list) and index < len(styles) else styles if isinstance(styles, int) else 0
                cells.append(Cell(value, style=style))
        self.rows.append(cells)
        return row_number

    def formula(self, row: int, col: int, formula: str, cached: float, *, style: int = 0,
                number_format: str = "#,##0.00") -> None:
        while len(self.rows) < row:
            self.rows.append([])
        while len(self.rows[row - 1]) < col:
            self.rows[row - 1].append(Cell())
        self.rows[row - 1][col - 1] = Cell(_finite(cached), formula.lstrip("="), style, number_format)


STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
<numFmts count="6">
<numFmt numFmtId="164" formatCode="#,##0"/><numFmt numFmtId="165" formatCode="#,##0.00"/>
<numFmt numFmtId="166" formatCode="0.0000"/><numFmt numFmtId="167" formatCode="0.00%"/>
<numFmt numFmtId="168" formatCode="0.00E+00"/><numFmt numFmtId="169" formatCode="#,##0.000000"/>
</numFmts>
<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>
<fills count="4"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F4E78"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFD9EAF7"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFB7C9D6"/></left><right style="thin"><color rgb="FFB7C9D6"/></right><top style="thin"><color rgb="FFB7C9D6"/></top><bottom style="thin"><color rgb="FFB7C9D6"/></bottom><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="10">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
<xf numFmtId="164" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="165" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="166" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="167" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="168" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="169" fontId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
<xf numFmtId="165" fontId="1" fillId="3" borderId="1" xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1"/>
</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _sheet_xml(sheet: Sheet) -> bytes:
    root = ET.Element(_q("worksheet"))
    if sheet.widths:
        cols = ET.SubElement(root, _q("cols"))
        for index, width in enumerate(sheet.widths, 1):
            ET.SubElement(cols, _q("col"), {"min": str(index), "max": str(index), "width": str(width), "customWidth": "1"})
    data = ET.SubElement(root, _q("sheetData"))
    for row_index, row in enumerate(sheet.rows, 1):
        element = ET.SubElement(data, _q("row"), {"r": str(row_index)})
        for col_index, cell in enumerate(row, 1):
            if cell.value is None and cell.formula is None:
                continue
            attrs = {"r": _ref(row_index, col_index), "s": str(cell.style)}
            if cell.formula is not None:
                value = ET.SubElement(element, _q("c"), attrs)
                ET.SubElement(value, _q("f")).text = cell.formula
                ET.SubElement(value, _q("v")).text = repr(_finite(cell.value))
            elif isinstance(cell.value, str):
                attrs["t"] = "inlineStr"
                value = ET.SubElement(element, _q("c"), attrs)
                inline = ET.SubElement(value, _q("is"))
                ET.SubElement(inline, _q("t")).text = cell.value
            elif isinstance(cell.value, bool):
                attrs["t"] = "b"
                value = ET.SubElement(element, _q("c"), attrs)
                ET.SubElement(value, _q("v")).text = "1" if cell.value else "0"
            elif cell.value is not None:
                value = ET.SubElement(element, _q("c"), attrs)
                ET.SubElement(value, _q("v")).text = repr(_finite(cell.value))
    ET.SubElement(root, _q("pageMargins"), {"left": "0.3", "right": "0.3", "top": "0.5", "bottom": "0.5", "header": "0.2", "footer": "0.2"})
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def write_workbook(path: str | Path, sheets: Iterable[Sheet]) -> Path:
    sheets = list(sheets)
    if len(sheets) != 7:
        raise ValueError("exactly seven sheets are required")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    content_types = ET.Element("Types", {"xmlns": "http://schemas.openxmlformats.org/package/2006/content-types"})
    ET.SubElement(content_types, "Default", {"Extension": "rels", "ContentType": "application/vnd.openxmlformats-package.relationships+xml"})
    ET.SubElement(content_types, "Default", {"Extension": "xml", "ContentType": "application/xml"})
    ET.SubElement(content_types, "Override", {"PartName": "/xl/workbook.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"})
    ET.SubElement(content_types, "Override", {"PartName": "/xl/styles.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"})
    for index in range(1, 8):
        ET.SubElement(content_types, "Override", {"PartName": f"/xl/worksheets/sheet{index}.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"})
    root_rels = ET.Element("Relationships", {"xmlns": PKG_REL_NS})
    ET.SubElement(root_rels, "Relationship", {"Id": "rId1", "Type": f"{REL_NS}/officeDocument", "Target": "xl/workbook.xml"})
    workbook = ET.Element(_q("workbook"))
    book_views = ET.SubElement(workbook, _q("bookViews"))
    ET.SubElement(book_views, _q("workbookView"), {"activeTab": "0"})
    sheet_nodes = ET.SubElement(workbook, _q("sheets"))
    for index, sheet in enumerate(sheets, 1):
        ET.SubElement(sheet_nodes, _q("sheet"), {"name": sheet.name, "sheetId": str(index), f"{{{REL_NS}}}id": f"rId{index}"})
    ET.SubElement(workbook, _q("calcPr"), {"calcId": "191029", "fullCalcOnLoad": "1"})
    workbook_rels = ET.Element("Relationships", {"xmlns": PKG_REL_NS})
    for index in range(1, 8):
        ET.SubElement(workbook_rels, "Relationship", {"Id": f"rId{index}", "Type": f"{REL_NS}/worksheet", "Target": f"worksheets/sheet{index}.xml"})
    ET.SubElement(workbook_rels, "Relationship", {"Id": "rId8", "Type": f"{REL_NS}/styles", "Target": "styles.xml"})
    with ZipFile(destination, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", ET.tostring(content_types, encoding="utf-8", xml_declaration=True))
        archive.writestr("_rels/.rels", ET.tostring(root_rels, encoding="utf-8", xml_declaration=True))
        archive.writestr("xl/workbook.xml", ET.tostring(workbook, encoding="utf-8", xml_declaration=True))
        archive.writestr("xl/_rels/workbook.xml.rels", ET.tostring(workbook_rels, encoding="utf-8", xml_declaration=True))
        archive.writestr("xl/styles.xml", STYLES)
        for index, sheet in enumerate(sheets, 1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", _sheet_xml(sheet))
    return destination


def _sheet_ref(name: str, row: int, col: int) -> str:
    return f"'{name}'!{_ref(row, col)}"


def write_tea_workbook(path: str | Path, snapshot: Mapping[str, Any], balances: Mapping[str, Any],
                       lca: Mapping[str, Any], pinch: Mapping[str, Any], exergy: Mapping[str, Any],
                       tea: Mapping[str, Any]) -> Path:
    """Materialize the complete linked engineering/economic workbook."""
    cfg = tea["config"]
    primary, secondary = tea["currency"], tea["secondary_currency"]
    hours, life, build = cfg["operating_hours_per_year"], cfg["project_life_years"], cfg["build_years"]
    ratio = cfg["cepci_target"] / cfg["cepci_base"]
    secondary_fx = fx_rate(cfg, primary, secondary)
    usd_to_primary = fx_rate(cfg, "USD", primary)

    equipment = tea["equipment"]
    eq_first = 4
    eq_last = eq_first + len(equipment) - 1
    s3 = Sheet(SHEET_NAMES[2], widths=[14, 13, 32, 13, 10, 18, 18, 18, 14, 18, 18, 45])
    s3.add(["设备定径与 CAPEX（双币种）"], styles=1)
    s3.add(["Turton 2001 基准价按 CEPCI 与 USD→主币种汇率修正；直接目标价不重复修正。"], styles=1)
    s3.add(["设备", "模块", "定径依据", "定径值", "单位", "2001基准费/USD",
            f"直接目标价/{primary}", f"目标裸购费/{primary}", "有效安装因子",
            f"安装费/{primary}", f"安装费/{secondary}", "范围/材料说明"], styles=2)
    for index, row in enumerate(equipment, eq_first):
        base_primary = row.get("base_cost_usd2001", 0.0)
        direct_primary = row.get("direct_cost_primary", 0.0)
        s3.add([row["block"], row["model"], row["sizing_basis"], row["size"], row["size_unit"],
                base_primary, direct_primary, row["bare_purchase_cost"], row["installation_factor"],
                row["installed_cost"], row["installed_cost"] * secondary_fx,
                row["range_note"] or row["material_note"]],
               styles=[0, 0, 0, 5, 0, 4, 4, 4, 5, 4, 4, 0])
        s3.formula(index, 8, f"F{index}*'01_总览与财务参数'!$B$5/'01_总览与财务参数'!$B$14*'01_总览与财务参数'!$B$15+G{index}", row["bare_purchase_cost"])
        s3.formula(index, 10, f"H{index}*I{index}", row["installed_cost"])
        s3.formula(index, 11, f"J{index}*'01_总览与财务参数'!$B$6", row["installed_cost"] * secondary_fx)
    bare_row = len(s3.rows) + 1
    contingency_row, capex_row = bare_row + 1, bare_row + 2
    s3.add(["裸购费合计", "", "", "", "", "", "", 0.0, "", 0.0, 0.0], styles=1)
    s3.formula(bare_row, 8, f"SUM(H{eq_first}:H{eq_last})" if equipment else "0", tea["capex"]["bare_purchase"][primary])
    s3.formula(bare_row, 10, f"SUM(J{eq_first}:J{eq_last})" if equipment else "0", tea["capex"]["installed"][primary])
    s3.formula(bare_row, 11, f"SUM(K{eq_first}:K{eq_last})" if equipment else "0", tea["capex"]["installed"][secondary])
    s3.add(["不可预见费", "", "", "", "", "", "", "", cfg["contingency_fraction"], tea["capex"]["contingency"][primary], tea["capex"]["contingency"][secondary]], styles=1)
    s3.formula(contingency_row, 10, f"J{bare_row}*I{contingency_row}", tea["capex"]["contingency"][primary])
    s3.formula(contingency_row, 11, f"K{bare_row}*I{contingency_row}", tea["capex"]["contingency"][secondary])
    s3.add(["总 CAPEX", "", "", "", "", "", "", "", "", tea["capex"]["total"][primary], tea["capex"]["total"][secondary]], styles=1)
    s3.formula(capex_row, 10, f"J{bare_row}+J{contingency_row}", tea["capex"]["total"][primary])
    s3.formula(capex_row, 11, f"K{bare_row}+K{contingency_row}", tea["capex"]["total"][secondary])

    utilities = tea["utilities"]
    utility_first = 4
    utility_last = utility_first + len(utilities) - 1
    s4 = Sheet(SHEET_NAMES[3], widths=[15, 22, 16, 16, 12, 16, 18, 28])
    s4.add(["公用工程与 OPEX"], styles=1)
    s4.add(["公用工程按原生账单 > 用户指定 > 温位推断优先级计价；年用量与小时量联动。"], styles=1)
    s4.add(["设备", "公用工程", "小时消耗量", "年用量", "单位", "单价", "年费用", "来源"], styles=2)
    for index, row in enumerate(utilities, utility_first):
        s4.add([row.get("block") or "全厂", row["utility"], row["quantity_per_h"], row["quantity"], row["unit"],
                row["unit_price"], row["annual_cost"], row["source"]],
               styles=[0, 0, 5, 5, 0, 4, 4, 0])
        s4.formula(index, 4, f"C{index}*'01_总览与财务参数'!$B$4", row["quantity"])
        s4.formula(index, 7, f"D{index}*F{index}" + ("*-1" if row["utility"].endswith("_credit") else ""), row["annual_cost"])
    utility_total_row = len(s4.rows) + 1
    s4.add(["公用工程合计", "", "", "", "", "", tea["opex"]["utilities"][primary]], styles=1)
    s4.formula(utility_total_row, 7, f"SUM(G{utility_first}:G{max(utility_first, utility_last)})" if utilities else "0", tea["opex"]["utilities"][primary])
    stream_header = len(s4.rows) + 1
    s4.add(["流股", "角色", "小时流量", "年量", "计价基准", "主币种单价", "年成本/抵扣", "原价币种"], styles=2)
    stream_first = stream_header + 1
    for offset, row in enumerate(tea["streams"]):
        index = stream_first + offset
        hourly_quantity = row["annual_quantity"] / hours
        s4.add([row["stream"], row["role"], hourly_quantity, row["annual_quantity"], row["quantity_unit"],
                row["price_primary"], row["annual_cost_or_credit"], row["price_currency"]],
               styles=[0, 0, 5, 5, 0, 4, 4, 0])
        s4.formula(index, 4, f"C{index}*'01_总览与财务参数'!$B$4", row["annual_quantity"])
        s4.formula(index, 7, f"D{index}*F{index}", row["annual_cost_or_credit"])
    stream_last = stream_first + len(tea["streams"]) - 1
    summary_row = len(s4.rows) + 1
    s4.add(["年付现 OPEX 汇总", "金额"], styles=2)
    feed_row, utility_row, maintenance_row = summary_row + 1, summary_row + 2, summary_row + 3
    carbon_row, credit_row, opex_row = summary_row + 4, summary_row + 5, summary_row + 6
    main_quantity_row = summary_row + 8
    s4.add(["原料成本", tea["opex"]["feed"][primary]])
    s4.formula(feed_row, 2, f'SUMIF(B{stream_first}:B{stream_last},"feed",G{stream_first}:G{stream_last})' if tea["streams"] else "0", tea["opex"]["feed"][primary])
    s4.add(["公用工程", tea["opex"]["utilities"][primary]])
    s4.formula(utility_row, 2, f"G{utility_total_row}", tea["opex"]["utilities"][primary])
    s4.add(["维保固定成本", tea["opex"]["maintenance"][primary]])
    s4.formula(maintenance_row, 2, f"'03_设备定径与CAPEX'!J{capex_row}*{cfg['maintenance_fraction_capex']}", tea["opex"]["maintenance"][primary])
    s4.add(["碳成本（跨表 06）", tea["opex"]["carbon"][primary]])
    s4.formula(carbon_row, 2, f"'06_LCA碳足迹明细'!B15*'01_总览与财务参数'!B12", tea["opex"]["carbon"][primary])
    s4.add(["副产抵扣", tea["opex"]["byproduct_credit"][primary]])
    s4.formula(credit_row, 2, f'SUMIF(B{stream_first}:B{stream_last},"byproduct",G{stream_first}:G{stream_last})' if tea["streams"] else "0", tea["opex"]["byproduct_credit"][primary])
    s4.add(["年付现 OPEX（不含碳，避免重复）", tea["opex"]["annual_cash"][primary] - tea["opex"]["carbon"][primary]], styles=1)
    s4.formula(opex_row, 2, f"B{feed_row}+B{utility_row}+B{maintenance_row}-B{credit_row}", tea["opex"]["annual_cash"][primary] - tea["opex"]["carbon"][primary])
    s4.add(["含碳年付现 OPEX", tea["opex"]["annual_cash"][primary]], styles=1)
    s4.formula(opex_row + 1, 2, f"B{opex_row}+B{carbon_row}", tea["opex"]["annual_cash"][primary])
    s4.add(["主产品年产量", next((row["annual_quantity"] for row in tea["streams"] if row["role"] == "main_product"), 0.0)], styles=1)
    s4.formula(main_quantity_row, 2, f'SUMIF(B{stream_first}:B{stream_last},"main_product",D{stream_first}:D{stream_last})' if tea["streams"] else "0",
               sum(row["annual_quantity"] for row in tea["streams"] if row["role"] == "main_product"))

    cash = tea["finance"]["cashflows"]
    s5 = Sheet(SHEET_NAMES[4], widths=[8, 14, 16, 16, 16, 16, 16, 16, 16, 16, 16, 16, 18, 14, 18, 18])
    s5.add(["动态现金流与 LCOP"], styles=1)
    s5.add(["建设期末投入流动资金；运营末年回收流动资金与固定资产残值。"], styles=1)
    s5.add(["年份", "阶段", "CAPEX", "流动资金变动", "折旧", "收入", "付现OPEX", "碳成本", "应税所得", "所得税", "残值回收", "流动资金回收", "净现金流", "折现系数", "折现现金流", "累计折现现金流"], styles=2)
    cash_first = 4
    cumulative = 0.0
    for offset, row in enumerate(cash):
        index = cash_first + offset
        year = row["year"]
        cumulative += row["discounted_cash_flow"]
        s5.add([year, row["phase"], row["capex"], row["working_capital_change"], row["depreciation"], row["revenue"], row["cash_opex"],
                row.get("carbon_cost", 0.0), row.get("taxable_income", 0.0), row["tax"], row["salvage_recovery"], row["working_capital_recovery"],
                row["free_cash_flow"], row["discount_factor"], row["discounted_cash_flow"], cumulative], styles=[3, 0, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 6, 4, 4])
        if row["phase"] == "construction":
            s5.formula(index, 3, f"'03_设备定径与CAPEX'!J{capex_row}/'01_总览与财务参数'!B10", row["capex"])
            wc_formula = f"'03_设备定径与CAPEX'!J{capex_row}*{cfg['working_capital_rule']['value']}" if cfg["working_capital_rule"]["method"] == "capex_fraction" else f"'04_公用工程与OPEX'!B{opex_row+1}*{cfg['working_capital_rule']['months']}/12"
            s5.formula(index, 4, wc_formula if year == build else "0", row["working_capital_change"])
            s5.formula(index, 13, f"-C{index}-D{index}", row["free_cash_flow"])
        else:
            s5.formula(index, 5, f"('03_设备定径与CAPEX'!J{capex_row}-'03_设备定径与CAPEX'!J{capex_row}*'01_总览与财务参数'!B11)/'01_总览与财务参数'!B9", row["depreciation"])
            s5.formula(index, 6, f'SUMIF(\'04_公用工程与OPEX\'!B{stream_first}:B{stream_last},"main_product",\'04_公用工程与OPEX\'!G{stream_first}:G{stream_last})', row["revenue"])
            s5.formula(index, 7, f"'04_公用工程与OPEX'!B{opex_row}", row["cash_opex"])
            s5.formula(index, 8, f"'04_公用工程与OPEX'!B{carbon_row}", row["carbon_cost"])
            s5.formula(index, 9, f"MAX(0,F{index}-G{index}-H{index}-E{index})", row["taxable_income"])
            s5.formula(index, 10, f"I{index}*'01_总览与财务参数'!B8", row["tax"])
            if year == build + life:
                s5.formula(index, 11, f"'03_设备定径与CAPEX'!J{capex_row}*'01_总览与财务参数'!B11", row["salvage_recovery"])
                s5.formula(index, 12, f"'05_动态现金流与LCOP'!D{cash_first+build-1}", row["working_capital_recovery"])
            else:
                s5.formula(index, 11, "0", row["salvage_recovery"])
                s5.formula(index, 12, "0", row["working_capital_recovery"])
            s5.formula(index, 13, f"F{index}-G{index}-H{index}-J{index}+K{index}+L{index}", row["free_cash_flow"])
        s5.formula(index, 14, f"1/(1+'01_总览与财务参数'!B7)^A{index}", row["discount_factor"], number_format="0.000000")
        s5.formula(index, 15, f"M{index}*N{index}", row["discounted_cash_flow"])
        s5.formula(index, 16, f"SUM(O${cash_first}:O{index})", cumulative)
    cash_last = cash_first + len(cash) - 1
    npv_row = len(s5.rows) + 1
    s5.add(["NPV", tea["finance"]["npv"]], styles=1)
    s5.formula(npv_row, 2, f"SUM(O{cash_first}:O{cash_last})", tea["finance"]["npv"])
    lcop_row = npv_row + 1
    s5.add(["LCOP", tea["finance"]["lcop"] or 0.0, tea["finance"].get("lcop_unit") or ""], styles=1)
    if tea["finance"]["lcop"] is not None:
        crf_formula = "IF('01_总览与财务参数'!B7=0,1/'01_总览与财务参数'!B9,'01_总览与财务参数'!B7/(1-(1+'01_总览与财务参数'!B7)^(-'01_总览与财务参数'!B9)))"
        s5.formula(lcop_row, 2, f"('03_设备定径与CAPEX'!J{capex_row}*{crf_formula}+'04_公用工程与OPEX'!B{opex_row+1})/'04_公用工程与OPEX'!B{main_quantity_row}", tea["finance"]["lcop"])
    sensitivity_header = len(s5.rows) + 1
    s5.add(["龙卷风敏感性", "低NPV", "高NPV", "|NPV高-低|"], styles=2)
    for row in tea["sensitivity"]:
        index = len(s5.rows) + 1
        s5.add([row["factor"], row["low_npv"], row["high_npv"], row["npv_swing"]], styles=[0, 4, 4, 4])
        s5.formula(index, 4, f"ABS(C{index}-B{index})", row["npv_swing"])
    mc_header = len(s5.rows) + 1
    s5.add(["蒙特卡洛汇总", "值"], styles=2)
    for offset, key in enumerate(("p5", "p50", "p95", "probability_npv_positive"), 1):
        s5.add([key, tea["monte_carlo"][key]], styles=[0, 7 if key.startswith("p") else 6])

    s6 = Sheet(SHEET_NAMES[5], widths=[34, 20, 18, 42])
    s6.add(["LCA 碳足迹明细（ISO 14040/14044）"], styles=1)
    s6.add(["Scope 1 烟囱 CO2 单独披露，不重复加入全厂碳平衡。"], styles=1)
    s6.add(["项目", "kg CO2e/h 或 t/年", "单位", "说明"], styles=2)
    scope1, scope2, scope3 = lca["scope_1"], lca["scope_2"], lca["scope_3"]
    lca_rows = [
        ("Scope 1 过程碳平衡", scope1["process_carbon_balance_kg_co2e_h"], "kg/h", "边界进料-产品碳平衡"),
        ("Scope 1 外部燃料", scope1["external_fuel_kg_co2e_h"], "kg/h", "燃料碳氧化"),
        ("Scope 1 烟囱直排 CO2（单独披露）", scope1["direct_stack_co2_kg_co2e_h"], "kg/h", "不重复加总"),
        ("Scope 1 合计", scope1["total_kg_co2e_h"], "kg/h", "过程+燃料"),
        ("Scope 2 电力", scope2["electricity_kg_co2e_h"], "kg/h", "用电量×电网因子"),
        ("Scope 2 热力", scope2["heat_kg_co2e_h"], "kg/h", "热负荷×热力因子"),
        ("Scope 2 合计", scope2["total_kg_co2e_h"], "kg/h", "电力+热力"),
        ("Scope 3 上游", scope3["upstream_kg_co2e_h"], "kg/h", "进料上游足迹"),
        ("Scope 3 副产抵扣", -scope3["avoided_credits_kg_co2e_h"], "kg/h", "负值抵扣"),
        ("Scope 3 合计", scope3["total_kg_co2e_h"], "kg/h", "上游+抵扣"),
        ("净排放", lca["net_kg_co2e_h"], "kg/h", "Scope 1+2+3"),
        ("年净排放", lca["net_t_co2e_year"], "t/年", "小时数联动"),
        ("功能单位碳强度", (lca.get("carbon_intensity") or {}).get("kg_co2e_per_t_product") or 0.0, "kg/t产品", "主产品功能单位"),
        ("年碳成本", lca.get("annual_carbon_cost", 0.0), primary + "/年", "跨表参数联动"),
        ("绿电情景净排放", (lca.get("one_at_a_time_ranges", {}).get("electricity_ef_kg_co2e_per_kwh", {}).get("low", {}).get("net_kg_co2e_h", lca["net_kg_co2e_h"])), "kg/h", "低碳电力敏感性")]
    for row in lca_rows:
        s6.add(list(row), styles=[0, 5, 0, 0])
    s6.formula(7, 2, "B4+B5", scope1["total_kg_co2e_h"])
    s6.formula(10, 2, "SUM(B8:B9)", scope2["total_kg_co2e_h"])
    s6.formula(13, 2, "SUM(B11:B12)", scope3["total_kg_co2e_h"])
    s6.formula(14, 2, "B7+B10+B13", lca["net_kg_co2e_h"])
    s6.formula(15, 2, "B14*'01_总览与财务参数'!B4/1000", lca["net_t_co2e_year"])
    s6.formula(17, 2, "B15*'01_总览与财务参数'!B12", lca.get("annual_carbon_cost", 0.0))

    s7 = Sheet(SHEET_NAMES[6], widths=[30, 18, 18, 18, 18, 18])
    s7.add(["夹点 GCC 与 㶲损分布"], styles=1)
    s7.add(["夹点目标", "值", "单位"], styles=2)
    pinch_rows = [("最小加热公用工程", pinch["QH_min_kW"], "kW"), ("最小冷却公用工程", pinch["QC_min_kW"], "kW"),
                  ("节能潜力", pinch["heating_saving_percent"] / 100.0, "%"), ("夹点移位温度", pinch.get("pinch_shifted_C") or 0.0, "C")]
    for row in pinch_rows:
        s7.add(list(row), styles=[0, 5, 0])
    baseline_heat = pinch.get("as_modelled_heating_kW") or 0.0
    s7.formula(5, 2, f"({baseline_heat!r}-B3)/{baseline_heat!r}" if baseline_heat else "0", pinch["heating_saving_percent"] / 100.0, number_format="0.00%")
    s7.add(["GCC 移位温度级联点", "热量", "单位"], styles=2)
    for point in pinch.get("gcc", []):
        s7.add([point["T_shift_C"], point["Q_kW"], "kW"], styles=[5, 4, 0])
    ex_header = len(s7.rows) + 1
    s7.add(["流股㶲", "物理㶲/W", "化学㶲/W", "总㶲/W", "基准", "状态"], styles=2)
    ex_first = ex_header + 1
    for offset, (sid, row) in enumerate(exergy.get("streams", {}).items()):
        index = ex_first + offset
        physical, chemical = row.get("physical_W"), row.get("chemical_W")
        if physical is None:
            s7.add([sid, "", chemical if chemical is not None else "", "", row.get("physical_datum_mode", ""), "MISSING_PHYSICAL_EXERGY"],
                   styles=[0, 0, 4, 0, 0, 0])
        else:
            s7.add([sid, physical, chemical if chemical is not None else "", row.get("total_W") or 0.0,
                    row.get("physical_datum_mode", ""), row.get("status", "")], styles=[0, 4, 4, 4, 0, 0])
            if chemical is not None:
                s7.formula(index, 4, f"B{index}+C{index}", row.get("total_W") or 0.0)
    loss_header = len(s7.rows) + 1
    s7.add(["设备㶲损降序", "㶲损/W", "占比", "状态"], styles=2)
    losses = exergy.get("block_exergy_destruction", [])
    total_loss = sum(abs(row["exergy_destruction_W"]) for row in losses)
    for offset, row in enumerate(losses, 1):
        index = loss_header + offset
        share = abs(row["exergy_destruction_W"]) / total_loss if total_loss else 0.0
        s7.add([row["block"], row["exergy_destruction_W"], share, row.get("loss_status", "")], styles=[0, 4, 7, 0])
        s7.formula(index, 3, f"ABS(B{index})/SUMPRODUCT(ABS(B${loss_header+1}:B${loss_header+len(losses)}))", share, number_format="0.00%")
    loss_total_row = len(s7.rows) + 1
    s7.add(["㶲损合计", sum(abs(row["exergy_destruction_W"]) for row in losses), 1.0 if losses else 0.0], styles=1)
    s7.formula(loss_total_row, 2, f"SUMPRODUCT(ABS(B{loss_header+1}:B{loss_header+len(losses)}))" if losses else "0",
               sum(abs(row["exergy_destruction_W"]) for row in losses))
    s7.formula(loss_total_row, 3, f"SUM(C{loss_header+1}:C{loss_header+len(losses)})" if losses else "0",
               1.0 if losses else 0.0, number_format="0.00%")

    s2 = Sheet(SHEET_NAMES[1], widths=[20, 18, 18, 18, 18, 20])
    s2.add(["物料与能量守恒"], styles=1)
    s2.add(["边界流股总表"], styles=2)
    s2.add(["流股", "边界", "质量流量/kg/h", "摩尔流量/kmol/h", "焓流/W", "温度/C"], styles=2)
    boundary = list(snapshot.get("topology", {}).get("boundary_feeds", [])) + list(snapshot.get("topology", {}).get("boundary_outlets", []))
    for sid in boundary:
        stream = snapshot.get("streams", {}).get(sid, {})
        s2.add([sid, "进料" if sid in snapshot.get("topology", {}).get("boundary_feeds", []) else "出料",
                stream.get("mass_flow_kg_h") or 0.0, stream.get("mole_flow_kmol_h") or 0.0,
                stream.get("H_flow_W") or 0.0, stream.get("T_C") or 0.0], styles=[0, 0, 5, 5, 4, 4])
    p1 = balances["P1"]
    p1_row = len(s2.rows) + 1
    s2.add(["P1 全厂质量闭合", "值", "状态"], styles=2)
    s2.add(["进料质量", p1["mass_in_kg_h"] or 0.0, p1["mass_status"]])
    s2.add(["出料质量", p1["mass_out_kg_h"] or 0.0, p1["mass_status"]])
    s2.add(["相对误差", p1["mass_rel_error"] or 0.0, p1["mass_status"]], styles=[0, 8, 0])
    s2.formula(p1_row + 3, 2, f"ABS(B{p1_row+2}-B{p1_row+1})/MAX(ABS(B{p1_row+1}),ABS(B{p1_row+2}),1E-9)", p1["mass_rel_error"] or 0.0, number_format="0.000000")
    s2.add(["P1 元素闭合", p1["element_status"]], styles=1)
    for element, row in p1["elements"].items():
        s2.add([element, row["in_kmol_h"], row["out_kmol_h"], row["rel_error"], row["status"]], styles=[0, 5, 5, 8, 0])
    p2_header = len(s2.rows) + 2
    s2.add(["P2 单元质量/焓平衡", "质量误差", "焓误差", "质量状态", "焓状态"], styles=2)
    for bid, row in balances["P2"].items():
        index = len(s2.rows) + 1
        s2.add([bid, row["mass_rel_error"] or 0.0, row["enthalpy_rel_error"] or 0.0, row["mass_status"], row["enthalpy_status"]], styles=[0, 8, 8, 0, 0])
        mass_formula = f"ABS({row['mass_out_kg_h'] or 0.0}-{row['mass_in_kg_h'] or 0.0})/MAX(ABS({row['mass_in_kg_h'] or 0.0}),ABS({row['mass_out_kg_h'] or 0.0}),1E-9)" if row["mass_rel_error"] is not None else "0"
        enthalpy_formula = f"ABS({row['enthalpy_out_W'] or 0.0}-{row['enthalpy_in_W'] or 0.0}-{row['external_energy_W'] or 0.0})/MAX(ABS({row['enthalpy_in_W'] or 0.0}),ABS({row['enthalpy_out_W'] or 0.0}),ABS({row['external_energy_W'] or 0.0}),1)" if row["enthalpy_rel_error"] is not None else "0"
        s2.formula(index, 2, mass_formula, row["mass_rel_error"] or 0.0, number_format="0.000000")
        s2.formula(index, 3, enthalpy_formula, row["enthalpy_rel_error"] or 0.0, number_format="0.000000")

    s1 = Sheet(SHEET_NAMES[0], widths=[34, 22, 18, 52])
    s1.add(["总览与财务参数"], styles=1)
    s1.add(["参数", "值", "单位", "说明"], styles=2)
    s1.add(["可调参数区：修改本表数值后，Excel 将按 fullCalcOnLoad 全量重算。"], styles=1)
    params = [("年运行小时", hours, "h/年", "全账本唯一事实源"), ("目标 CEPCI", cfg["cepci_target"], "index", "设备费跨表修正"),
              (f"{primary}→{secondary} 汇率", secondary_fx, f"{secondary}/{primary}", "主副币种统一换算"),
              ("贴现率", cfg["discount_rate"], "%", "全局唯一贴现率"),
              ("所得税率", cfg["tax_rate"], "%", "DCF 税负"), ("运营年限", life, "年", "不含建设期"), ("建设年限", build, "年", "分年投资"),
              ("固定资产残值率", cfg["salvage_fraction"], "%", "运营末年回收"), ("碳价", cfg["carbon_price_per_t_co2e"], primary + "/tCO2e", "LCA 跨表成本"),
              ("主币种", primary, "", "同步输出 " + secondary), ("CEPCI 基准", cfg["cepci_base"], "index", "Turton CAPCOST"),
              ("USD→主币种汇率", usd_to_primary, f"{primary}/USD", "Turton 2001 基准价修正")]
    for row in params:
        style = 7 if row[0] in {"贴现率", "所得税率", "固定资产残值率"} else 5 if isinstance(row[1], (int, float)) else 0
        s1.add(list(row), styles=[0, style, 0, 0])
    s1.add(["核心技术经济碳排 KPI", "值", "单位"], styles=2)
    kpis = [("总 CAPEX", tea["capex"]["total"][primary], primary), ("NPV", tea["finance"]["npv"], primary),
            ("LCOP", tea["finance"]["lcop"] or 0.0, tea["finance"].get("lcop_unit") or primary),
            ("年净碳排放", lca["net_t_co2e_year"], "tCO2e/年"),
            ("夹点节能潜力", pinch["heating_saving_percent"] / 100.0, "%")]
    for label, value, unit in kpis:
        s1.add([label, value, unit], styles=[0, 4, 0])
    s1.formula(17, 2, f"'03_设备定径与CAPEX'!J{capex_row}", tea["capex"]["total"][primary])
    s1.formula(18, 2, f"'05_动态现金流与LCOP'!B{npv_row}", tea["finance"]["npv"])
    s1.formula(19, 2, f"'05_动态现金流与LCOP'!B{lcop_row}", tea["finance"]["lcop"] or 0.0)
    s1.formula(20, 2, f"'06_LCA碳足迹明细'!B15", lca["net_t_co2e_year"])
    s1.formula(21, 2, f"'07_夹点GCC与㶲损分布'!B5", pinch["heating_saving_percent"] / 100.0, number_format="0.00%")
    return write_workbook(path, [s1, s2, s3, s4, s5, s6, s7])
