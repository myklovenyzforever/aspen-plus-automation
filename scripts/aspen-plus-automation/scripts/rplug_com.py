"""Strict golden-BKP backend for the verified RPLUG kinetic-reactor shape."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any, Callable

SCRIPT_PATH = Path(__file__).resolve()
PROJECT_ROOT = SCRIPT_PATH.parents[3]
PORTABLE_ROOT = SCRIPT_PATH.parents[1]
PORTABLE_GOLDEN = PORTABLE_ROOT / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
PROJECT_GOLDEN = PROJECT_ROOT / "assets" / "rplug_golden" / "Optimization-Example-1.bkp"
DEFAULT_GOLDEN = PORTABLE_GOLDEN if PORTABLE_GOLDEN.is_file() else PROJECT_GOLDEN if PROJECT_GOLDEN.is_file() else PORTABLE_GOLDEN
GOLDEN_SHA256 = "943857cf38ae626c7a0d6959c2e95f3f27b6bce58ac7a267416e89d3fd78de7d"


class RplugSpecError(ValueError):
    pass


def matches_golden_candidate(spec: Any) -> bool:
    """Return whether the strict, locally verified golden-BKP shape applies."""
    if not isinstance(spec, dict) or not isinstance(spec.get("blocks"), list):
        return False
    if any(spec.get(key) for key in (
        "design_specs", "recycle", "recycles", "calculators", "henry_components",
        "chemistry", "property_options",
    )):
        return False
    blocks = [block for block in spec["blocks"] if isinstance(block, dict)]
    if len(blocks) != 1 or str(blocks[0].get("type", "")).strip().upper() != "RPLUG":
        return False
    if any(blocks[0].get(key) is not None for key in ("property_method",)):
        return False
    parameters = blocks[0].get("parameters")
    if not isinstance(parameters, dict) or any(key in parameters for key in ("PDROP", "TEMP", "T-SPEC")):
        return False
    if not isinstance(spec.get("streams"), list) or len(spec["streams"]) != 2:
        return False
    if str(spec.get("property_method", "")).strip().upper() != "PENG-ROB":
        return False
    declarations = spec.get("components")
    if not isinstance(declarations, list):
        return False
    components = {
        str(item if isinstance(item, str) else item.get("id", "")).strip().upper()
        for item in declarations if isinstance(item, (str, dict))
    }
    return components in ({"CO", "H2", "MEOH"}, {"CO", "H2", "CH3OH"})


def has_golden_bkp(golden_path: str | Path | None = None) -> bool:
    """Return whether the locally supplied optional golden template exists."""
    path = Path(golden_path) if golden_path is not None else DEFAULT_GOLDEN
    try:
        return path.is_file()
    except OSError:
        return False


def uses_rplug(spec: Any, *, golden_path: str | Path | None = None) -> bool:
    if not isinstance(spec, dict) or not isinstance(spec.get("blocks"), list):
        return False
    if not any(
        isinstance(block, dict)
        and isinstance(block.get("type"), str)
        and block["type"].strip().upper() == "RPLUG"
        for block in spec["blocks"]
    ):
        return False
    backend = str(spec.get("rplug_backend", "auto")).strip().upper()
    if backend == "INP":
        return False
    if backend == "GOLDEN_BKP":
        if not has_golden_bkp(golden_path):
            raise RplugSpecError(
                "GOLDEN_BKP backend requires a local Optimization-Example-1.bkp; "
                "supply golden_path or set rplug_backend to 'inp'"
            )
        return True
    return matches_golden_candidate(spec) and has_golden_bkp(golden_path)


def _replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RplugSpecError(f"golden {label} marker is missing or ambiguous: {count}")
    return text.replace(old, new, 1)


def _replace_span(text: str, start: str, end: str, new: str, label: str) -> str:
    start_index = text.find(start)
    if start_index < 0 or text.find(start, start_index + 1) >= 0:
        raise RplugSpecError(f"golden {label} start marker is missing or ambiguous")
    end_index = text.find(end, start_index + len(start))
    if end_index < 0:
        raise RplugSpecError(f"golden {label} end marker is missing")
    return text[:start_index] + new + text[end_index + len(end):]


def _wrap_bkp(text: str, limit: int = 120) -> str:
    wrapped = []
    for source_line in text.split("\n"):
        line = source_line
        while len(line) > limit:
            cut = line.rfind(" ", 0, limit + 1)
            while cut > 0 and line[:cut].count('"') % 2:
                cut = line.rfind(" ", 0, cut)
            if cut <= 0:
                raise RplugSpecError("cannot wrap a golden BKP record without splitting a token")
            wrapped.append(line[:cut])
            line = line[cut + 1:]
        wrapped.append(line)
    return "\n".join(wrapped)


def _remove_optimization(text: str) -> str:
    start = text.find('OPTIMIZATION "O-1" ?')
    end = text.find('REPORT \nREPORT ?', start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        raise RplugSpecError("golden optimization section is missing")
    text = text[:start] + text[end:]
    pattern = re.compile(
        r"^ DSET (?:OPTIMIZATION O-1|CONVERGENCE SQP \$OLVER01)\b.*?(?=^ DSET |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    text, count = pattern.subn("", text)
    if count < 2:
        raise RplugSpecError("golden optimization DSET records are missing")
    return text


def _properties(text: str) -> str:
    old = ''' = IDEAL GOPSETNAME = IDEAL PARCON = -2 \\ ? PROPERTIES "OPTION-SETS" IDEAL ? 
\\ PARAM BASE = IDEAL \\ ? PROPERTIES "OPTION-SETS" NRTL ? \\ PARAM BASE = NRTL 
'''
    new = ''' = "PENG-ROB" GOPSETNAME = "PENG-ROB" PARCON = -2 \\ ? PROPERTIES "OPTION-SETS" "PENG-ROB" ? 
\\ PARAM BASE = "PENG-ROB" 
'''
    return _replace_once(text, old, new, "property")


def _component_definition(component: str) -> str:
    if component == "CO":
        return 'CID = CO ANAME = CO OUTNAME = CO TYPE = CONV DBNAME1 = "CARBON-MONOXIDE" ANAME1 = "CO"'
    return f'CID = {component} ANAME = CH4O OUTNAME = {component} TYPE = CONV DBNAME1 = "METHANOL" ANAME1 = "CH4O"'


def _add_components(text: str, methanol: str) -> str:
    addition = (
        " / " + _component_definition("CO") + " /\n "
        + _component_definition(methanol) + " "
    )
    marker = '\\ ? COMPONENTS "COMP-LIST" GLOBAL'
    text = _replace_once(text, marker, addition + marker, "component-list")
    structures = (
        'PROPERTIES "MOLEC-STRUCT" CO ? ? '
        f'PROPERTIES "MOLEC-STRUCT" {methanol} ? ? PROPERTIES\n'
    )
    marker = 'PARAMETERS BINARY SCALAR "RKTKIJ-1"'
    return _replace_once(text, marker, structures + marker, "molecular-structure")


def _shape(document: dict[str, Any]) -> dict[str, Any]:
    if len(document["block_order"]) != 1:
        raise RplugSpecError("golden RPLUG backend requires exactly one RPLUG block and no other blocks")
    block_id = document["block_order"][0]
    block = document["blocks"][block_id]
    if block["type"] != "RPLUG":
        raise RplugSpecError("golden RPLUG backend requires exactly one RPLUG block and no other blocks")
    if len(document["stream_order"]) != 2:
        raise RplugSpecError("golden RPLUG backend requires exactly one feed and one product stream")
    roles = {
        stream["id"].strip().upper(): stream.get("role", "").strip().upper()
        for stream in document["spec"]["streams"]
    }
    inputs = [item for item in document["connections"] if item["block"] == block_id and item["direction"] == "input"]
    outputs = [item for item in document["connections"] if item["block"] == block_id and item["direction"] == "output"]
    if len(inputs) != 1 or len(outputs) != 1 or inputs[0]["port"] != "IN" or outputs[0]["port"] != "OUT":
        raise RplugSpecError("golden RPLUG backend requires one IN and one OUT connection")
    feed_id = inputs[0]["stream"]
    product_id = outputs[0]["stream"]
    if feed_id == product_id or roles.get(feed_id) != "FEED" or roles.get(product_id) != "PRODUCT":
        raise RplugSpecError("golden RPLUG backend requires an external feed and product")
    if set(document["stream_order"]) != {feed_id, product_id}:
        raise RplugSpecError("golden RPLUG backend rejects streams outside the verified two-stream shape")
    if document["design_specs"] or document["recycle"]:
        raise RplugSpecError("golden RPLUG backend does not support design specs or recycle")
    spec = document["spec"]
    if any(spec.get(key) for key in ("recycles", "calculators", "henry_components", "chemistry", "property_options")):
        raise RplugSpecError("golden RPLUG backend does not support non-golden flowsheet extensions")
    if block.get("property_method") is not None or any(key in block["parameters"] for key in ("PDROP", "TEMP", "T-SPEC")):
        raise RplugSpecError("golden RPLUG backend does not support extended block parameters")
    if document["property_method"] != "PENG-ROB":
        raise RplugSpecError("golden RPLUG backend requires PENG-ROB")
    components = {declaration["id"] for declaration in document["components"]}
    methanol_ids = components & {"MEOH", "CH3OH"}
    if len(methanol_ids) != 1 or components != {"CO", "H2", next(iter(methanol_ids))}:
        raise RplugSpecError("golden RPLUG backend requires exactly CO, H2, and MEOH or CH3OH")
    methanol = next(iter(methanol_ids))
    if len(document["reactions"]) != 1:
        raise RplugSpecError("golden RPLUG backend requires exactly one reaction set")
    reaction_set = document["reactions"][0]
    reaction_id = reaction_set["id"].strip().upper()
    if reaction_id == "R-1":
        raise RplugSpecError("golden reaction id R-1 is reserved for the original reaction set")
    reaction_type = reaction_set["type"].strip().upper()
    if reaction_type not in {"POWERLAW", "LHHW"}:
        raise RplugSpecError("golden RPLUG backend supports POWERLAW and LHHW only")
    if block["parameters"]["REACTION_SET"].strip().upper() != reaction_id:
        raise RplugSpecError("RPLUG REACTION_SET does not match the injected reaction id")
    if len(reaction_set["reactions"]) != 1:
        raise RplugSpecError("golden RPLUG backend requires exactly one kinetic reaction")
    reaction = reaction_set["reactions"][0]
    expected_contract = {
        "phase": "V",
        "concentration_basis": "PARTIALPRES",
        "pressure_unit": "N/SQM",
        "rate_unit": "KMOL/CUM-S" if reaction_type == "POWERLAW" else "KMOL/KG-S",
    }
    for key, expected in expected_contract.items():
        if reaction.get(key) != expected:
            raise RplugSpecError(f"golden {reaction_type} {key} must be {expected}")
    stoichiometry = {key.strip().upper(): value for key, value in reaction["stoichiometry"].items()}
    if stoichiometry != {"CO": -1, "H2": -2, methanol: 1}:
        raise RplugSpecError("golden RPLUG supports only CO + 2 H2 -> methanol stoichiometry")
    if reaction_type == "POWERLAW":
        parameters = block["parameters"]
        if parameters.get("CAT-PRESENT") != "NO" or "CAT-RHO" in parameters or "BED-VOIDAGE" in parameters:
            raise RplugSpecError("golden POWERLAW requires CAT-PRESENT=NO and no catalyst parameters")
        exponents = {key.strip().upper(): value for key, value in reaction["exponents"].items()}
        if exponents != {"CO": 1, "H2": 2, methanol: 0}:
            raise RplugSpecError("golden POWERLAW exponents must be CO=1, H2=2, methanol=0")
    else:
        if block["parameters"].get("CAT-PRESENT") != "YES":
            raise RplugSpecError("golden LHHW requires CAT-PRESENT=YES")
        forward = {key.strip().upper(): value for key, value in reaction["forward_exponents"].items()}
        reverse = {key.strip().upper(): value for key, value in reaction["reverse_exponents"].items()}
        if forward != {"CO": 1, "H2": 2, methanol: 0}:
            raise RplugSpecError("golden LHHW forward exponents must be CO=1, H2=2, methanol=0")
        if reverse != {"CO": 0, "H2": 0, methanol: 1}:
            raise RplugSpecError("golden LHHW reverse exponents must be CO=0, H2=0, methanol=1")
        for key in ("forward_equilibrium", "reverse_equilibrium"):
            if reaction[key]["D"] != 0:
                raise RplugSpecError("golden LHHW equilibrium D coefficients must be zero")
    feed = document["streams"][feed_id]
    if feed.get("composition_basis") != "MOLE-FRAC":
        raise RplugSpecError("golden RPLUG feed requires MOLE-FRAC composition")
    if set(feed["composition"]) - {"CO", "H2", methanol}:
        raise RplugSpecError("golden RPLUG feed contains an unsupported component")
    return {
        "block": block,
        "reaction_set": reaction_set,
        "reaction": reaction,
        "feed": feed,
        "feed_id": feed_id,
        "product_id": product_id,
        "methanol": methanol,
    }


def _render_feed(shape: dict[str, Any], convert: Callable, number: Callable) -> str:
    feed = shape["feed"]
    temperature = convert(feed["temperature"], "temperature", "RPLUG feed temperature") - 273.15
    pressure = convert(feed["pressure"], "pressure", "RPLUG feed pressure")
    flow = convert(feed["flow"], "flow", "RPLUG feed flow")
    methanol = shape["methanol"]
    composition = {key: 0.0 for key in ("C2H4", "C2H2", "CH4", "H2", "CO", methanol)}
    composition.update(feed["composition"])
    records = []
    for component, value in composition.items():
        records.append(f"SSID1 = MIXED CID = {component} FLOW = {number(value)} <-4> <0>")
    return (
        f"SUBSTREAM SSID = MIXED TEMP = {number(temperature)} <22> <4> "
        f"PRES = {number(pressure)} <20> <5> BASIS = \"MOLE-FRAC\" "
        f"FLOWBASE = MOLE TOTFLOW = {number(flow)} <-89> <3> TOTAL = 1. <-4> <0> "
        f"JUNK = {len(records)} \\ \\ MOLE-FLOW " + " /  ".join(records)
    )


def _render_block(shape: dict[str, Any], convert: Callable, number: Callable) -> str:
    block = shape["block"]
    parameters = block["parameters"]
    length = convert(parameters["LENGTH"], "length", "RPLUG LENGTH")
    diameter = convert(parameters["DIAM"], "length", "RPLUG DIAM")
    if "PRES" in parameters:
        pressure = convert(parameters["PRES"], "pressure", "RPLUG PRES")
    else:
        pressure = convert(shape["feed"]["pressure"], "pressure", "RPLUG feed pressure")
    reaction_id = shape["reaction_set"]["id"].strip().upper()
    catalyst = "CAT-PRESENT = NO"
    if shape["reaction_set"]["type"].strip().upper() == "LHHW":
        density = convert(parameters["CAT-RHO"], "density", "RPLUG CAT-RHO") / 1000
        catalyst = (
            f'CAT-PRESENT = YES BED-VOIDAGE = {number(parameters["BED-VOIDAGE"])} <0> <0> '
            f'CAT-RHO = {number(density)} <3> <3>'
        )
    return (
        f'? BLOCK RPLUG {block["id"]} ? ; "SI-CBAR_MOLE" ; ; ICON1 ; \\\n'
        f'PARAM TYPE = ADIABATIC NTUBE = {parameters["NTUBE"]} LENGTH = {number(length)} <17> <1> '
        f'DIAM = {number(diameter)} <17> <1> PRES = {number(pressure)} <20> <5> '
        'U = 200. <16> <1> OPT-TSPEC = "CONST-TEMP" CHK-NTUBE = YES '
        f'REAC-TEMP = 2150. <22> <4> PHASE = V {catalyst} \\ \\ \n'
        'COOLANT CTEMP = 2000. <22> <4> \\ \\ \n'
        f'REACTIONS RXN-ID = ( "{reaction_id}" )'
    )


def _equilibrium_values(prefix: str, values: dict[str, Any], number: Callable) -> str:
    rendered = (
        f'{prefix}-A = {number(values["A"])} <0> <0> '
        f'{prefix}-B = {number(values["B"])} <0> <0>'
    )
    if values["C"] != 0:
        rendered += f' {prefix}-C = {number(values["C"])} <0> <0>'
    return rendered


def _render_lhhw(shape: dict[str, Any], convert: Callable, number: Callable) -> str:
    reaction_set = shape["reaction_set"]
    reaction = shape["reaction"]
    reaction_id = reaction_set["id"].strip().upper()
    methanol = shape["methanol"]
    pre_exponential = number(reaction["pre_exponential"])
    activation = number(convert(reaction["activation_energy"], "activation_energy", "LHHW activation_energy"))
    reference = number(convert(reaction["t_reference"], "temperature", "LHHW t_reference"))
    return (
        f'? REACTIONS LHHW "{reaction_id}" ? ; "SI_MOLE" ; \\\n'
        ' REAC-DATA R-D-REACNO = 1 PHASE = V R-D-CBASIS = PARTIALPRES '
        f'PRE-EXP = {pre_exponential} <0> <0> ACT-ENERGY = {activation} <39> <1> '
        f'T-REF = {reference} <22> <1> \\\n'
        ' STOIC REACNO = 1 STOIC-CID = CO STOIC-SUBS = MIXED COEF = -1 <0> <0> '
        'EXPONENT = 1 <0> <0> EXPON = 0 <0> <0> /  REACNO = 1 STOIC-CID = H2 '
        'STOIC-SUBS = MIXED COEF = -2 <0> <0> EXPONENT = 2 <0> <0> EXPON = 0 <0> <0> \\\n'
        f' STOIC1 REACNO1 = 1 STOIC-CID1 = {methanol} STOIC-SUBS1 = MIXED '
        'COEF1 = 1 <0> <0> EXPONENT1 = 0 <0> <0> EXPON1 = 1 <0> <0> \\\n'
        f' DFORCE-EQ-1 REACNO-DF1 = 1 {_equilibrium_values("DF1", reaction["forward_equilibrium"], number)} \\\n'
        f' DFORCE-EQ-2 REACNO-DF2 = 1 {_equilibrium_values("DF2", reaction["reverse_equilibrium"], number)} \\\n'
        f' FORCONTROL FCVAR1 = {methanol} \\\n\n'
    )


def _render_reaction(shape: dict[str, Any], convert: Callable, number: Callable) -> str:
    if shape["reaction_set"]["type"].strip().upper() == "LHHW":
        return _render_lhhw(shape, convert, number)
    reaction_set = shape["reaction_set"]
    reaction = shape["reaction"]
    reaction_id = reaction_set["id"].strip().upper()
    methanol = shape["methanol"]
    pre_exponential = number(reaction["pre_exponential"])
    activation = number(convert(reaction["activation_energy"], "activation_energy", "POWERLAW activation_energy"))
    reference = number(convert(reaction["t_reference"], "temperature", "POWERLAW t_reference"))
    return (
        f'? REACTIONS POWERLAW "{reaction_id}" ? ; "SI_MOLE" ; \\\n'
        f' REAC-DATA R-D-REACNO = 1 PHASE = V R-D-CBASIS = PARTIALPRES '
        f'PRE-EXP = {pre_exponential} <0> <0> ACT-ENERGY = {activation} <39> <1> '
        f'T-REF = {reference} <22> <1> \\\n'
        ' STOIC REACNO = 1 STOIC-CID = CO STOIC-SUBS = MIXED COEF = -1 <0> <0> '
        'EXPONENT = 1 <0> <0> /  REACNO = 1 STOIC-CID = H2 STOIC-SUBS = MIXED '
        'COEF = -2 <0> <0> EXPONENT = 2 <0> <0> \\\n'
        f' STOIC1 REACNO1 = 1 STOIC-CID1 = {methanol} STOIC-SUBS1 = MIXED '
        'COEF1 = 1 <0> <0> EXPONENT1 = 0 <0> <0> \\\n'
        f' FORCONTROL FCVAR1 = {methanol} \\\n\n'
    )


def render_bkp(
    document: dict[str, Any],
    *,
    convert: Callable,
    format_number: Callable,
    golden_path: str | Path = DEFAULT_GOLDEN,
) -> str:
    shape = _shape(document)
    golden = Path(golden_path)
    if not golden.is_file():
        raise RplugSpecError(
            f"golden BKP not found: {golden}; supply a local template or use rplug_backend='inp'"
        )
    raw = golden.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != GOLDEN_SHA256:
        raise RplugSpecError(f"golden BKP SHA-256 mismatch: {golden}: {digest}")
    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    text = _remove_optimization(text)
    text = _properties(text)
    text = _add_components(text, shape["methanol"])
    text = _replace_span(
        text,
        "SUBSTREAM SSID = MIXED TEMP = 800.",
        "FLOW = 1. <-4> <0>",
        _render_feed(shape, convert, format_number),
        "feed",
    )
    text = _replace_span(
        text,
        "? BLOCK RPLUG RPLUG ?",
        'REACTIONS RXN-ID = ( "R-1" )',
        _render_block(shape, convert, format_number),
        "RPLUG block",
    )
    text = _replace_once(
        text,
        " GRAPHICS_BACKUP",
        _render_reaction(shape, convert, format_number) + " GRAPHICS_BACKUP",
        "reaction insertion",
    )
    block_id = shape["block"]["id"]
    feed_id = shape["feed_id"]
    product_id = shape["product_id"]
    text = _replace_once(
        text,
        "BLKID = RPLUG BLKTYPE = RPLUG IN = ( FEED M0-1 ) OUT = ( PRODUCT M0-1 )",
        f"BLKID = {block_id} BLKTYPE = RPLUG IN = ( {feed_id} M0-1 ) OUT = ( {product_id} M0-1 )",
        "flowsheet block",
    )
    text = _replace_once(text, "MATERIAL FEED ?", f"MATERIAL {feed_id} ?", "feed stream")
    text = re.sub(r"(?m)^( DSET BLOCK )RPLUG( RPLUG )", rf"\g<1>{block_id}\g<2>", text)
    text = _replace_once(text, "FVN-BLOCK = \nRPLUG", f"FVN-BLOCK = \n{block_id}", "constraint block")
    text = re.sub(r"(?m)^( DSET STREAM MATERIAL )FEED( STR_MAIN )", rf"\g<1>{feed_id}\g<2>", text)
    text = re.sub(r"(?m)^( DSET STREAM MATERIAL )PRODUCT( STR_MAIN )", rf"\g<1>{product_id}\g<2>", text)
    return _wrap_bkp(text)
