"""Declarative block ports, parameter contracts, and offline validation rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re
from typing import Any


LEGAL_PROPERTY_METHODS = frozenset({
    "PENG-ROB", "SRK", "RK-SOAVE", "PR-BM", "PSRK", "LK-PLOCK",
    "NRTL", "NRTL-RK", "NRTL-HOC", "UNIQUAC", "UNIQ-RK", "UNIQ-HOC",
    "UNIFAC", "UNIFAC-LL", "ELECNRTL", "ENRTL-RK", "ENRTL-HF",
    "IDEAL", "STEAM-TA", "SR-POLAR", "BK10", "PITZER", "WILSON", "PRSM",
    "CHAO-SEA", "GRAYSON", "BWR-LS", "HYSPR",
})
ACTIVITY_METHODS = frozenset({
    "UNIQUAC", "UNIQ-RK", "UNIQ-HOC", "NRTL", "NRTL-RK", "NRTL-HOC",
    "UNIFAC", "UNIFAC-LL",
})
CUBIC_METHODS = frozenset({"PENG-ROB", "SRK", "RK-SOAVE"})
PETROLEUM_EOS_METHODS = CUBIC_METHODS | {
    "PR-BM", "PSRK", "LK-PLOCK", "PRSM", "CHAO-SEA", "GRAYSON", "BWR-LS", "HYSPR",
}

PARAMETER_KEYS = {
    "HEATER": {"TEMP", "PRES", "DUTY", "VFRAC"},
    "FLASH2": {"TEMP", "PRES", "DUTY", "VFRAC"},
    "RSTOIC": {"TEMP", "PRES", "DUTY", "VFRAC", "STOIC", "CONV"},
    "MIXER": set(),
    "FSPLIT": {"MOLE-FRAC", "MOLE-FLOW"},
    "HEATX": {
        "CALC-TYPE", "SPEC", "VALUE", "PRES-HOT", "PRES-COLD", "MIN-TAPP", "AREA",
        "U-OPTION", "F-OPTION", "CALC-METHOD",
    },
    "RADFRAC": {
        "NSTAGE", "ALGORITHM", "MAXOL", "DAMPING", "CONDENSER", "REBOILER",
        "FEEDS", "PRODUCTS", "PRESSURE", "COL-SPECS", "SPECS", "VARIES",
        "REAC-STAGES", "HOLD-UP",
    },
    "DSTWU": {
        "LIGHTKEY", "RECOVL", "HEAVYKEY", "RECOVH", "PTOP", "PBOT",
        "NSTAGE", "RR", "OPT-NTRR",
    },
    "DISTL": {"NSTAGE", "FEED-LOC", "RR", "PTOP", "PBOT", "D:F", "D_OVER_F"},
    "RGIBBS": {"PRES", "TEMP", "DUTY", "NPHASE", "VALID-PHASES", "INERTS"},
    "REQUIL": {"PRES", "TEMP", "DUTY", "STOIC", "TEMP-APPROACH", "NREAC", "T-EST"},
    "RYIELD": {"PRES", "TEMP", "DUTY", "MASS-YIELD"},
    "RPLUG": {
        "TYPE", "LENGTH", "DIAM", "NTUBE", "PHASE", "PRES", "PDROP", "TEMP", "T-SPEC",
        "CAT-PRESENT", "CAT-RHO", "BED-VOIDAGE", "REACTION_SET",
    },
    "RCSTR": {"VOL", "TEMP", "PRES", "NPHASE", "PHASE", "PHASE-VOL-FR", "REACTION_SET"},
    "PUMP": {"PRES", "DELP", "PRATIO", "POWER", "EFF", "DEFF"},
    "COMPR": {"TYPE", "PRES", "DELP", "PRATIO", "POWER", "SEFF", "MEFF"},
    "MCOMPR": {
        "NSTAGE", "TYPE", "PRES", "PRATIO", "SEFF", "MEFF", "COOLER-TEMP", "COOLER-PDROP",
    },
    "VALVE": {"P-OUT", "P-DROP", "PRES", "DELP", "VALID-PHASES"},
    "FLASH3": {"TEMP", "PRES", "DUTY", "VFRAC"},
    "DECANTER": {"PRES", "TEMP", "DUTY", "L2-COMPS", "L2-CUTOFF"},
    "SEP": {"FRACS"},
    "SEP2": {"FRACS"},
    "MHEATX": {"STREAMS", "MIN-TAPP"},
    "PETROFRAC": {
        "NSTAGE", "FEEDS", "PRODUCTS", "PRESSURE", "COL-SPECS", "FURNACE",
        "PUMPAROUNDS", "STRIPPERS", "DSPECS", "ALGORITHM", "MAXOL",
    },
    "MULTIFRAC": {
        "COLUMNS", "FEEDS", "PRODUCTS", "CONNECT_STREAMS", "ALGORITHM", "MAXOL",
    },
}
ALLOWED_BLOCK_TYPES = frozenset(PARAMETER_KEYS)
_NEW_BLOCK_TYPES = frozenset({
    "PUMP", "COMPR", "MCOMPR", "VALVE", "FLASH3", "DECANTER", "SEP", "SEP2", "MHEATX",
    "RGIBBS", "REQUIL", "RYIELD", "DSTWU", "DISTL", "PETROFRAC", "MULTIFRAC",
})
_NUMBERED_PORT = re.compile(r"(HOT|COLD)-(IN|OUT)([1-9][0-9]*)")
_MEASUREMENT_KEYS = {
    "TEMP", "PRES", "DUTY", "VFRAC", "DELP", "PRATIO", "POWER", "EFF", "DEFF",
    "SEFF", "MEFF", "COOLER-TEMP", "COOLER-PDROP", "P-OUT", "P-DROP", "L2-CUTOFF", "MIN-TAPP",
    "PTOP", "PBOT", "T-EST",
}


def canonical_port(block_type: str, port: str) -> tuple[str, str] | None:
    """Resolve public aliases to the explicit port used by the INP writer."""
    block_type = block_type.strip().upper()
    name = port.strip().upper()
    if block_type in {"HEATER", "RCSTR", "RPLUG", "RSTOIC", "RYIELD", "PUMP", "COMPR", "MCOMPR", "VALVE"}:
        if name in {"IN", "FEED"}:
            return "input", "IN"
        if name in {"OUT", "PRODUCT"}:
            return "output", "OUT"
        if block_type == "MCOMPR" and name in {"LIQ", "LIQUID"}:
            return "output", "LIQ"
    if block_type == "RGIBBS":
        if name in {"IN", "FEED"}:
            return "input", "IN1"
        match = re.fullmatch(r"(?:IN|FEED)([1-9][0-9]*)", name)
        if match:
            return "input", f"IN{int(match.group(1))}"
        if name in {"OUT", "PRODUCT"}:
            return "output", "OUT"
    if block_type == "REQUIL":
        if name in {"IN", "FEED"}:
            return "input", "IN1"
        match = re.fullmatch(r"(?:IN|FEED)([1-9][0-9]*)", name)
        if match:
            return "input", f"IN{int(match.group(1))}"
        if name in {"V", "VAP", "VAPOR"}:
            return "output", "VAP"
        if name in {"L", "LIQ", "LIQUID"}:
            return "output", "LIQ"
    if block_type in {"FLASH2", "FLASH3"}:
        if name in {"IN", "FEED"}:
            return "input", "IN"
        if name in {"V", "VAP", "VAPOR"}:
            return "output", "VAP"
        if name in {"LIQ", "LIQUID"}:
            return "output", "LIQ" if block_type == "FLASH2" else "LIQ1"
        if block_type == "FLASH3" and name in {"LIQ1", "LIQ2", "L1", "L2"}:
            return "output", {"L1": "LIQ1", "L2": "LIQ2"}.get(name, name)
    if block_type == "HEATX":
        aliases = {
            "HOT-IN": "HOT-IN", "HOT": "HOT-IN", "HOT-FEED": "HOT-IN", "HOTIN": "HOT-IN",
            "COLD-IN": "COLD-IN", "COLD": "COLD-IN", "COLD-FEED": "COLD-IN", "COLDIN": "COLD-IN",
            "HOT-OUT": "HOT-OUT", "HOT-PRODUCT": "HOT-OUT", "HOTOUT": "HOT-OUT",
            "COLD-OUT": "COLD-OUT", "COLD-PRODUCT": "COLD-OUT", "COLDOUT": "COLD-OUT",
        }
        return ("input", aliases[name]) if name in aliases and aliases[name].endswith("IN") else (
            ("output", aliases[name]) if name in aliases else None
        )
    if block_type in {"DSTWU", "DISTL"}:
        if name in {"IN", "FEED"}:
            return "input", "IN"
        if name in {"DIST", "TOP", "OUT1", "VAP"}:
            return "output", "DIST"
        if name in {"BOT", "BOTTOM", "BOTTOMS", "OUT2", "LIQ"}:
            return "output", "BOT"
    if block_type in {"RADFRAC", "PETROFRAC", "MULTIFRAC"}:
        if name in {"IN", "FEED"}:
            return "input", "FEED1"
        match = re.fullmatch(r"(?:IN|FEED)([1-9][0-9]*)", name)
        if match:
            return "input", f"FEED{int(match.group(1))}"
        if block_type == "PETROFRAC":
            if name == "STEAM":
                return "input", "STEAM"
            match = re.fullmatch(r"STRIP-STEAM([1-9][0-9]*)", name)
            if match:
                return "input", f"STRIP-STEAM{int(match.group(1))}"
        if block_type == "MULTIFRAC":
            if name in {"OUT", "PRODUCT"}:
                return "output", "OUT1"
            match = re.fullmatch(r"(?:OUT|PRODUCT)([1-9][0-9]*)", name)
            if match:
                return "output", f"OUT{int(match.group(1))}"
            return None
        if name in {"OUT", "PRODUCT", "VAP", "DIST"}:
            return "output", "OUT1"
        if name in {"LIQ", "BOT"}:
            return "output", "OUT2"
        match = re.fullmatch(r"(?:OUT|PRODUCT)([1-9][0-9]*)", name)
        if match:
            return "output", f"OUT{int(match.group(1))}"
    if block_type == "MIXER":
        if name in {"OUT", "PRODUCT"}:
            return "output", "OUT"
        if name in {"IN", "FEED"}:
            return "input", "IN1"
        match = re.fullmatch(r"(?:IN|FEED)([1-9][0-9]*)", name)
        if match:
            return "input", f"IN{int(match.group(1))}"
    if block_type == "FSPLIT":
        if name in {"IN", "FEED"}:
            return "input", "IN"
        if name in {"OUT", "PRODUCT"}:
            return "output", "OUT1"
        match = re.fullmatch(r"OUT([1-9][0-9]*)", name)
        if match:
            return "output", f"OUT{int(match.group(1))}"
    if block_type == "DECANTER":
        if name in {"IN", "FEED"}:
            return "input", "IN"
        match = re.fullmatch(r"IN([1-9][0-9]*)", name)
        if match:
            return "input", f"IN{int(match.group(1))}"
        if name in {"LIQ1", "L1"}:
            return "output", "LIQ1"
        if name in {"LIQ2", "L2"}:
            return "output", "LIQ2"
    if block_type == "SEP":
        if name in {"IN", "FEED"}:
            return "input", "IN"
        match = re.fullmatch(r"IN([1-9][0-9]*)", name)
        if match:
            return "input", f"IN{int(match.group(1))}"
        match = re.fullmatch(r"OUT([1-9][0-9]*)", name)
        if match:
            return "output", f"OUT{int(match.group(1))}"
    if block_type == "SEP2":
        if name in {"IN", "FEED"}:
            return "input", "IN"
        if name in {"TOP", "OUT1"}:
            return "output", "TOP"
        if name in {"BOT", "BOTTOM", "OUT2"}:
            return "output", "BOT"
    if block_type == "MHEATX":
        match = _NUMBERED_PORT.fullmatch(name)
        if match:
            side, direction, index = match.groups()
            return ("input" if direction == "IN" else "output"), f"{side}-{direction}{index}"
    return None


def validate_ports(block_type: str, inputs: Sequence[str], outputs: Sequence[str]) -> None:
    """Raise ValueError unless the explicit topology satisfies the block contract."""
    block_type = block_type.strip().upper()
    ins, outs = set(inputs), set(outputs)
    if len(ins) != len(inputs) or len(outs) != len(outputs):
        raise ValueError("duplicate block ports")
    valid = False
    if block_type in {"HEATER", "RCSTR", "RPLUG", "RSTOIC", "RYIELD", "PUMP", "COMPR", "VALVE"}:
        valid = ins == {"IN"} and outs == {"OUT"}
    elif block_type == "RGIBBS":
        valid = outs == {"OUT"}
        valid = valid and (ins == {"IN1"} or ins == {f"IN{i}" for i in range(1, len(ins) + 1)})
    elif block_type == "REQUIL":
        valid = outs == {"VAP", "LIQ"}
        valid = valid and (ins == {"IN1"} or ins == {f"IN{i}" for i in range(1, len(ins) + 1)})
    elif block_type == "MCOMPR":
        valid = ins == {"IN"} and outs in ({"OUT"}, {"OUT", "LIQ"})
    elif block_type == "FLASH2":
        valid = ins == {"IN"} and outs == {"VAP", "LIQ"}
    elif block_type == "FLASH3":
        valid = ins == {"IN"} and outs == {"VAP", "LIQ1", "LIQ2"}
    elif block_type == "HEATX":
        valid = ins == {"HOT-IN", "COLD-IN"} and outs == {"HOT-OUT", "COLD-OUT"}
    elif block_type in {"DSTWU", "DISTL"}:
        valid = ins == {"IN"} and outs == {"DIST", "BOT"}
    elif block_type in {"RADFRAC", "PETROFRAC", "MULTIFRAC"}:
        valid = bool(ins) and bool(outs)
        feed_ports = {port for port in ins if re.fullmatch(r"FEED[1-9][0-9]*", port)}
        extra_inputs = ins - feed_ports
        valid = valid and bool(feed_ports)
        valid = valid and feed_ports == {f"FEED{i}" for i in range(1, len(feed_ports) + 1)}
        valid = valid and outs == {f"OUT{i}" for i in range(1, len(outs) + 1)}
        if block_type == "PETROFRAC":
            valid = valid and all(
                port == "STEAM" or re.fullmatch(r"STRIP-STEAM[1-9][0-9]*", port)
                for port in extra_inputs
            )
        else:
            valid = valid and not extra_inputs
    elif block_type == "MIXER":
        valid = bool(ins) and outs == {"OUT"}
        valid = valid and ins == {f"IN{i}" for i in range(1, len(ins) + 1)}
    elif block_type == "FSPLIT":
        valid = ins == {"IN"} and len(outs) >= 2
        valid = valid and outs == {f"OUT{i}" for i in range(1, len(outs) + 1)}
    elif block_type == "DECANTER":
        valid = bool(ins) and outs == {"LIQ1", "LIQ2"}
        valid = valid and (ins == {"IN"} or ins == {f"IN{i}" for i in range(1, len(ins) + 1)})
    elif block_type == "SEP":
        valid = bool(ins) and len(outs) >= 2
        valid = valid and (ins == {"IN"} or ins == {f"IN{i}" for i in range(1, len(ins) + 1)})
        valid = valid and outs == {f"OUT{i}" for i in range(1, len(outs) + 1)}
    elif block_type == "SEP2":
        valid = ins == {"IN"} and outs == {"TOP", "BOT"}
    elif block_type == "MHEATX":
        valid = bool(ins) and len(ins) == len(outs)
        parsed: dict[str, tuple[str, str, int]] = {}
        for port in ins | outs:
            match = _NUMBERED_PORT.fullmatch(port)
            if not match:
                valid = False
                break
            side, direction, index = match.groups()
            parsed[port] = (side, direction, int(index))
            counterpart = f"{side}-{'OUT' if direction == 'IN' else 'IN'}{index}"
            if counterpart not in (outs if direction == "IN" else ins):
                valid = False
                break
        if valid:
            for side in ("HOT", "COLD"):
                indices = sorted(
                    parsed[port][2] for port in ins
                    if parsed[port][0] == side and parsed[port][1] == "IN"
                )
                valid = valid and bool(indices) and indices == list(range(1, len(indices) + 1))
    if not valid:
        raise ValueError(f"{block_type} block does not have its required explicit ports")


def _number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _measurement_number(value: Any) -> float | int | None:
    if isinstance(value, dict):
        if set(value) != {"value", "unit"} or not isinstance(value.get("unit"), str) or not value["unit"].strip():
            return None
        value = value.get("value")
    return value if _number(value) else None


def _bounded(parameters: Mapping[str, Any], key: str, lower: float, upper: float | None = None) -> None:
    if key not in parameters:
        return
    number = _measurement_number(parameters[key])
    if number is None or number <= lower or (upper is not None and number > upper):
        interval = f"({lower}, {upper}]" if upper is not None else f"> {lower}"
        raise ValueError(f"{key} must be {interval}")


def _validate_mapping_keys(value: Mapping[Any, Any], label: str) -> None:
    seen: set[str] = set()
    for key in value:
        if not isinstance(key, str):
            raise ValueError(f"{label} keys must be strings")
        folded = key.strip().casefold()
        if folded in seen:
            raise ValueError(f"{label} has duplicate key after case folding: {key}")
        seen.add(folded)


def _positive_measurement(value: Any) -> bool:
    number = _measurement_number(value)
    return number is not None and number > 0


def _integer_in_range(value: Any, lower: int, upper: int) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and lower <= value <= upper


def _flow_basis(value: Any, default: str = "MOLE") -> str:
    basis = str(value or default).strip().upper()
    if basis not in {"MOLE", "MASS", "STDVOL"}:
        raise ValueError(f"flow_basis must be MOLE, MASS, or STDVOL, got {value!r}")
    return basis


def _validate_flow_pair(record: Mapping[str, Any], label: str, *, required: bool = False) -> None:
    has_flow, has_basis = "flow" in record, "flow_basis" in record
    if required and not has_flow:
        raise ValueError(f"{label}.flow is required")
    if has_flow != has_basis and not (has_flow and not has_basis):
        raise ValueError(f"{label}.flow and flow_basis must be provided together")
    if has_flow and not _positive_measurement(record["flow"]):
        raise ValueError(f"{label}.flow must be positive")
    if has_basis:
        _flow_basis(record["flow_basis"])


def _validate_pressure_records(value: Any, nstage: Any, label: str) -> None:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a non-empty list")
    for index, record in enumerate(value):
        item_label = f"{label}[{index}]"
        if not isinstance(record, Mapping):
            raise ValueError(f"{item_label} must be an object")
        if set(record) - {"stage", "value", "unit"}:
            raise ValueError(f"{item_label} has unsupported fields")
        if not isinstance(nstage, int) or not _integer_in_range(record.get("stage"), 1, nstage):
            raise ValueError(f"{item_label}.stage must be between 1 and NSTAGE")
        measured = record.get("value")
        if "unit" in record:
            measured = {"value": measured, "unit": record.get("unit")}
        if not _positive_measurement(measured):
            raise ValueError(f"{item_label}.value must be a positive pressure measurement")


def _validate_petrofrac(parameters: Mapping[str, Any], input_streams: set[str] | None, output_streams: set[str]) -> None:
    label = "PETROFRAC parameters"
    for key in ("NSTAGE", "FEEDS", "PRODUCTS", "PRESSURE"):
        if key not in parameters:
            raise ValueError(f"{label} requires {key}")
    nstage = parameters["NSTAGE"]
    if isinstance(nstage, bool) or not isinstance(nstage, int) or nstage < 2:
        raise ValueError("PETROFRAC NSTAGE must be an integer >= 2")
    if "MAXOL" in parameters and (
        isinstance(parameters["MAXOL"], bool) or not isinstance(parameters["MAXOL"], int) or parameters["MAXOL"] <= 0
    ):
        raise ValueError("PETROFRAC MAXOL must be a positive integer")

    feeds = parameters["FEEDS"]
    if not isinstance(feeds, list) or not feeds:
        raise ValueError("PETROFRAC FEEDS must be a non-empty list")
    feed_streams: list[str] = []
    furnace_feed = False
    for index, record in enumerate(feeds):
        item_label = f"PETROFRAC FEEDS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {"stream", "stage", "convention"}:
            raise ValueError(f"{item_label} has invalid fields")
        stream = record.get("stream")
        if not isinstance(stream, str) or not stream.strip():
            raise ValueError(f"{item_label}.stream must be a non-empty string")
        stream = stream.strip()
        if input_streams is not None and stream.casefold() not in input_streams:
            raise ValueError(f"{item_label}.stream is not connected to a block input")
        if not _integer_in_range(record.get("stage"), 1, nstage):
            raise ValueError(f"{item_label}.stage must be between 1 and NSTAGE")
        convention = str(record.get("convention", "ON-STAGE")).strip().upper()
        if convention not in {"ON-STAGE", "FURNACE", "ABOVE-STAGE"}:
            raise ValueError(f"{item_label}.convention is unsupported")
        furnace_feed = furnace_feed or convention == "FURNACE"
        feed_streams.append(stream.casefold())
    if len(set(feed_streams)) != len(feed_streams):
        raise ValueError("PETROFRAC FEEDS contains duplicate streams")

    products = parameters["PRODUCTS"]
    if not isinstance(products, list) or not products:
        raise ValueError("PETROFRAC PRODUCTS must be a non-empty list")
    claimed_outputs: list[str] = []
    product_streams: set[str] = set()
    for index, record in enumerate(products):
        item_label = f"PETROFRAC PRODUCTS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {"stream", "stage", "phase", "flow", "flow_basis"}:
            raise ValueError(f"{item_label} has invalid fields")
        stream = record.get("stream")
        if not isinstance(stream, str) or not stream.strip():
            raise ValueError(f"{item_label}.stream must be a non-empty string")
        stream = stream.strip()
        if stream.casefold() not in output_streams:
            raise ValueError(f"{item_label}.stream is not connected to a block output")
        if not _integer_in_range(record.get("stage"), 1, nstage):
            raise ValueError(f"{item_label}.stage must be between 1 and NSTAGE")
        if record.get("phase") not in {"V", "L", "W", "TL"}:
            raise ValueError(f"{item_label}.phase must be V, L, W, or TL")
        _validate_flow_pair(record, item_label)
        product_streams.add(stream.casefold())
        claimed_outputs.append(stream.casefold())

    _validate_pressure_records(parameters["PRESSURE"], nstage, "PETROFRAC PRESSURE")
    col_specs = parameters.get("COL-SPECS", {})
    if not isinstance(col_specs, Mapping):
        raise ValueError("PETROFRAC COL-SPECS must be an object")
    allowed_col_specs = {"CTYPE", "CONDENSER", "MOLE-RR", "MOLE-RDV", "QC", "QN", "DP-STAGE", "DP-COL"}
    if set(col_specs) - allowed_col_specs:
        raise ValueError(f"PETROFRAC COL-SPECS has unsupported keys: {sorted(set(col_specs) - allowed_col_specs)}")

    furnace = parameters.get("FURNACE")
    if furnace_feed and furnace is None:
        raise ValueError("PETROFRAC FURNACE is required for FURNACE feed convention")
    if furnace is not None:
        if not furnace_feed:
            raise ValueError("PETROFRAC FURNACE requires a FURNACE feed convention")
        if not isinstance(furnace, Mapping):
            raise ValueError("PETROFRAC FURNACE must be an object")
        aliases = {
            "model": "FRN-MODEL", "FRN-MODEL": "FRN-MODEL",
            "pressure": "FRN-PRES", "FRN-PRES": "FRN-PRES",
            "temperature": "FRN-TEMP", "TEMP": "FRN-TEMP", "FRN-TEMP": "FRN-TEMP",
            "overflash": "BASIS-OVFL", "BASIS-OVFL": "BASIS-OVFL",
            "vfrac": "VFRAC", "VFRAC": "VFRAC", "duty": "DUTY", "DUTY": "DUTY",
        }
        normalized: dict[str, Any] = {}
        for key, value in furnace.items():
            if key not in aliases:
                raise ValueError(f"PETROFRAC FURNACE has unsupported field: {key}")
            name = aliases[key]
            if name in normalized:
                raise ValueError(f"PETROFRAC FURNACE has duplicate alias for {name}")
            normalized[name] = value
        if normalized.get("FRN-MODEL", "FLASH") not in {"FLASH", "FLASH-BYPASS", "SINGLE-STAGE"}:
            raise ValueError("PETROFRAC FURNACE FRN-MODEL is unsupported")
        if not _positive_measurement(normalized.get("FRN-PRES")):
            raise ValueError("PETROFRAC FURNACE FRN-PRES must be positive")
        heat_keys = set(normalized) & {"FRN-TEMP", "BASIS-OVFL", "VFRAC", "DUTY"}
        if not heat_keys:
            raise ValueError("PETROFRAC FURNACE requires at least one heat specification")
        if "BASIS-OVFL" in normalized:
            value = _measurement_number(normalized["BASIS-OVFL"])
            if value is None or not 0 < value < 1:
                raise ValueError("PETROFRAC FURNACE BASIS-OVFL must be between 0 and 1")
        if "VFRAC" in normalized:
            value = _measurement_number(normalized["VFRAC"])
            if value is None or not 0 <= value <= 1:
                raise ValueError("PETROFRAC FURNACE VFRAC must be between 0 and 1")

    pumparound_ids: set[str] = set()
    pumparounds = parameters.get("PUMPAROUNDS", [])
    if not isinstance(pumparounds, list):
        raise ValueError("PETROFRAC PUMPAROUNDS must be a list")
    for index, record in enumerate(pumparounds):
        item_label = f"PETROFRAC PUMPAROUNDS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {
            "id", "draw_stage", "return_stage", "flow", "flow_basis", "duty", "temp", "temperature",
        }:
            raise ValueError(f"{item_label} has invalid fields")
        identifier = record.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", identifier) or len(identifier) > 8:
            raise ValueError(f"{item_label}.id must be an Aspen ID of at most 8 characters")
        if identifier.casefold() in pumparound_ids:
            raise ValueError(f"{item_label}.id is duplicated")
        pumparound_ids.add(identifier.casefold())
        if not _integer_in_range(record.get("draw_stage"), 1, nstage) or not _integer_in_range(record.get("return_stage"), 1, nstage):
            raise ValueError(f"{item_label} stages must be between 1 and NSTAGE")
        if record["draw_stage"] == record["return_stage"]:
            raise ValueError(f"{item_label} draw_stage and return_stage must differ")
        _validate_flow_pair(record, item_label, required=True)
        duty = "duty" in record
        temp = "temp" in record or "temperature" in record
        if duty == temp or (("temp" in record) and ("temperature" in record)):
            raise ValueError(f"{item_label} requires exactly one of duty, temp, or temperature")
        if temp:
            key = "temp" if "temp" in record else "temperature"
            if _measurement_number(record[key]) is None:
                raise ValueError(f"{item_label}.{key} must be a finite temperature measurement")

    stripper_ids: set[str] = set()
    strippers = parameters.get("STRIPPERS", [])
    if not isinstance(strippers, list):
        raise ValueError("PETROFRAC STRIPPERS must be a list")
    for index, record in enumerate(strippers):
        item_label = f"PETROFRAC STRIPPERS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {
            "id", "nstages", "liquid_draw_stage", "vapor_return_stage", "product_stream",
            "bottoms_flow", "flow_basis", "steam_stream", "liquid_return_stage",
        }:
            raise ValueError(f"{item_label} has invalid fields")
        identifier = record.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", identifier) or len(identifier) > 8:
            raise ValueError(f"{item_label}.id must be an Aspen ID of at most 8 characters")
        if identifier.casefold() in stripper_ids:
            raise ValueError(f"{item_label}.id is duplicated")
        stripper_ids.add(identifier.casefold())
        nstages = record.get("nstages")
        if isinstance(nstages, bool) or not isinstance(nstages, int) or nstages < 1:
            raise ValueError(f"{item_label}.nstages must be an integer >= 1")
        for key in ("liquid_draw_stage", "vapor_return_stage"):
            if not _integer_in_range(record.get(key), 1, nstage):
                raise ValueError(f"{item_label}.{key} must be between 1 and NSTAGE")
        if "liquid_return_stage" in record and not _integer_in_range(record["liquid_return_stage"], 1, nstage):
            raise ValueError(f"{item_label}.liquid_return_stage must be between 1 and NSTAGE")
        product = record.get("product_stream")
        if not isinstance(product, str) or product.strip().casefold() not in output_streams:
            raise ValueError(f"{item_label}.product_stream is not connected to a block output")
        product_streams.add(product.strip().casefold())
        if not _positive_measurement(record.get("bottoms_flow")):
            raise ValueError(f"{item_label}.bottoms_flow must be positive")
        if "flow_basis" in record:
            _flow_basis(record["flow_basis"])
        if "steam_stream" in record:
            steam = record["steam_stream"]
            if not isinstance(steam, str) or input_streams is None or steam.strip().casefold() not in input_streams:
                raise ValueError(f"{item_label}.steam_stream is not connected to a block input")
        claimed_outputs.append(product.strip().casefold())

    if len(set(claimed_outputs)) != len(claimed_outputs):
        raise ValueError("PETROFRAC PRODUCTS/STRIPPERS contain duplicate output streams")
    if set(claimed_outputs) != output_streams:
        missing = sorted(output_streams - set(claimed_outputs))
        extra = sorted(set(claimed_outputs) - output_streams)
        raise ValueError(f"PETROFRAC PRODUCTS/STRIPPERS must exactly cover block outputs (missing={missing}, extra={extra})")

    dspec_ids: set[str] = set()
    dspecs = parameters.get("DSPECS", [])
    if not isinstance(dspecs, list):
        raise ValueError("PETROFRAC DSPECS must be a list")
    for index, record in enumerate(dspecs):
        item_label = f"PETROFRAC DSPECS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {
            "id", "type", "value", "stage", "stream", "pct", "vary_type", "vary_target",
        }:
            raise ValueError(f"{item_label} has invalid fields")
        identifier = record.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, (int, str)) or not str(identifier).strip():
            raise ValueError(f"{item_label}.id must be an integer or non-empty string")
        id_key = str(identifier).strip().casefold()
        if id_key in dspec_ids:
            raise ValueError(f"{item_label}.id is duplicated")
        dspec_ids.add(id_key)
        if record.get("type") not in {"TEMP", "STDVOL-FLOW", "MOLE-FLOW", "MASS-FLOW", "D86T"}:
            raise ValueError(f"{item_label}.type is unsupported")
        if _measurement_number(record.get("value")) is None:
            raise ValueError(f"{item_label}.value must be finite")
        if "stage" in record and not _integer_in_range(record["stage"], 1, nstage):
            raise ValueError(f"{item_label}.stage must be between 1 and NSTAGE")
        if "stream" in record and (
            not isinstance(record["stream"], str) or record["stream"].strip().casefold() not in product_streams
        ):
            raise ValueError(f"{item_label}.stream must reference a product stream")
        if "pct" in record:
            pct = _measurement_number(record["pct"])
            if pct is None or not 0 <= pct <= 100:
                raise ValueError(f"{item_label}.pct must be between 0 and 100")
        if record.get("vary_type") not in {None, "PA-DUTY", "PA-TEMP", "FURNACE-DUTY", "PROD-FLOW"}:
            raise ValueError(f"{item_label}.vary_type is unsupported")
        target = record.get("vary_target")
        if target is not None:
            if not isinstance(target, str):
                raise ValueError(f"{item_label}.vary_target must be a string")
            if record.get("vary_type") in {"PA-DUTY", "PA-TEMP"} and target.casefold() not in pumparound_ids:
                raise ValueError(f"{item_label}.vary_target must reference a PUMPAROUNDS id")
            if record.get("vary_type") == "PROD-FLOW" and target.casefold() not in product_streams:
                raise ValueError(f"{item_label}.vary_target must reference a product stream")


def _validate_multifrac(
    parameters: Mapping[str, Any], input_streams: set[str] | None,
    output_streams: set[str], external_stream_ids: set[str],
) -> None:
    label = "MULTIFRAC parameters"
    for key in ("COLUMNS", "FEEDS", "PRODUCTS", "CONNECT_STREAMS"):
        if key not in parameters:
            raise ValueError(f"{label} requires {key}")
    if "MAXOL" in parameters and (
        isinstance(parameters["MAXOL"], bool) or not isinstance(parameters["MAXOL"], int) or parameters["MAXOL"] <= 0
    ):
        raise ValueError("MULTIFRAC MAXOL must be a positive integer")
    columns = parameters["COLUMNS"]
    if not isinstance(columns, list) or len(columns) < 2:
        raise ValueError("MULTIFRAC COLUMNS must contain at least two columns")
    by_index: dict[int, Mapping[str, Any]] = {}
    for index, record in enumerate(columns):
        item_label = f"MULTIFRAC COLUMNS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {
            "index", "nstages", "condenser", "reboiler", "pressure", "rr",
            "distillate_rate", "bottoms_rate", "condenser_duty", "reboiler_duty",
        }:
            raise ValueError(f"{item_label} has invalid fields")
        column_index = record.get("index")
        if isinstance(column_index, bool) or not isinstance(column_index, int) or not 1 <= column_index <= len(columns):
            raise ValueError(f"{item_label}.index must be between 1 and K")
        if column_index in by_index:
            raise ValueError(f"{item_label}.index is duplicated")
        by_index[column_index] = record
        nstages = record.get("nstages")
        if isinstance(nstages, bool) or not isinstance(nstages, int) or nstages < 1:
            raise ValueError(f"{item_label}.nstages must be an integer >= 1")
        if record.get("condenser", "NONE") not in {"NONE", "TOTAL", "PARTIAL-V", "PARTIAL-VL"}:
            raise ValueError(f"{item_label}.condenser is unsupported")
        if record.get("reboiler", "NONE") not in {"NONE", "KETTLE", "THERMOSYPHON"}:
            raise ValueError(f"{item_label}.reboiler is unsupported")
        _validate_pressure_records(record.get("pressure"), nstages, f"{item_label}.pressure")
        for key in ("rr", "distillate_rate", "bottoms_rate"):
            if key in record and (_measurement_number(record[key]) is None or _measurement_number(record[key]) < 0):
                raise ValueError(f"{item_label}.{key} must be non-negative")
        for key in ("condenser_duty", "reboiler_duty"):
            if key in record and _measurement_number(record[key]) is None:
                raise ValueError(f"{item_label}.{key} must be finite")
    if set(by_index) != set(range(1, len(columns) + 1)):
        raise ValueError("MULTIFRAC COLUMNS index must cover 1..K continuously")

    feeds = parameters["FEEDS"]
    if not isinstance(feeds, list) or not feeds:
        raise ValueError("MULTIFRAC FEEDS must be a non-empty list")
    seen_feeds: set[str] = set()
    for index, record in enumerate(feeds):
        item_label = f"MULTIFRAC FEEDS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {"stream", "column", "stage", "convention"}:
            raise ValueError(f"{item_label} has invalid fields")
        stream = record.get("stream")
        if not isinstance(stream, str) or input_streams is None or stream.strip().casefold() not in input_streams:
            raise ValueError(f"{item_label}.stream is not connected to a block input")
        folded = stream.strip().casefold()
        if folded in seen_feeds:
            raise ValueError(f"{item_label}.stream is duplicated")
        seen_feeds.add(folded)
        column_index = record.get("column")
        if isinstance(column_index, bool) or not isinstance(column_index, int) or column_index not in by_index:
            raise ValueError(f"{item_label}.column must be between 1 and K")
        nstages = by_index[column_index]["nstages"]
        if not _integer_in_range(record.get("stage"), 1, nstages):
            raise ValueError(f"{item_label}.stage is outside its column")
        if str(record.get("convention", "ON-STAGE")).strip().upper() not in {"ON-STAGE", "ABOVE-STAGE"}:
            raise ValueError(f"{item_label}.convention is unsupported")
    if input_streams is not None and seen_feeds != input_streams:
        raise ValueError("MULTIFRAC FEEDS must exactly cover block inputs")

    products = parameters["PRODUCTS"]
    if not isinstance(products, list) or not products:
        raise ValueError("MULTIFRAC PRODUCTS must be a non-empty list")
    seen_products: set[str] = set()
    for index, record in enumerate(products):
        item_label = f"MULTIFRAC PRODUCTS[{index}]"
        if not isinstance(record, Mapping) or set(record) - {"stream", "column", "stage", "phase", "flow", "flow_basis"}:
            raise ValueError(f"{item_label} has invalid fields")
        stream = record.get("stream")
        if not isinstance(stream, str) or stream.strip().casefold() not in output_streams:
            raise ValueError(f"{item_label}.stream is not connected to a block output")
        folded = stream.strip().casefold()
        if folded in seen_products:
            raise ValueError(f"{item_label}.stream is duplicated")
        seen_products.add(folded)
        column_index = record.get("column")
        if isinstance(column_index, bool) or not isinstance(column_index, int) or column_index not in by_index:
            raise ValueError(f"{item_label}.column must be between 1 and K")
        nstages = by_index[column_index]["nstages"]
        if not _integer_in_range(record.get("stage"), 1, nstages):
            raise ValueError(f"{item_label}.stage is outside its column")
        if record.get("phase") not in {"V", "L", "W", "TL"}:
            raise ValueError(f"{item_label}.phase must be V, L, W, or TL")
        _validate_flow_pair(record, item_label)

    connects = parameters["CONNECT_STREAMS"]
    if not isinstance(connects, list) or not connects:
        raise ValueError("MULTIFRAC CONNECT_STREAMS must be a non-empty list")
    adjacency: dict[int, set[int]] = {index: set() for index in by_index}
    seen_ids: set[int] = set()
    seen_pseudos: set[str] = set()
    for position, record in enumerate(connects, 1):
        item_label = f"MULTIFRAC CONNECT_STREAMS[{position - 1}]"
        if not isinstance(record, Mapping) or set(record) - {
            "id", "source_col", "source_stage", "dest_col", "dest_stage", "phase", "flow", "flow_basis",
            "duty", "temp", "temperature", "pseudo_stream",
        }:
            raise ValueError(f"{item_label} has invalid fields")
        record_id = record.get("id")
        if isinstance(record_id, bool) or not isinstance(record_id, int) or record_id != position:
            raise ValueError(f"{item_label}.id must cover 1..M continuously")
        if record_id in seen_ids:
            raise ValueError(f"{item_label}.id is duplicated")
        seen_ids.add(record_id)
        source_col, dest_col = record.get("source_col"), record.get("dest_col")
        for key, column_index in (("source_col", source_col), ("dest_col", dest_col)):
            if isinstance(column_index, bool) or not isinstance(column_index, int) or column_index not in by_index:
                raise ValueError(f"{item_label}.{key} must be between 1 and K")
        if not _integer_in_range(record.get("source_stage"), 1, by_index[source_col]["nstages"]):
            raise ValueError(f"{item_label}.source_stage is outside its column")
        if not _integer_in_range(record.get("dest_stage"), 1, by_index[dest_col]["nstages"]):
            raise ValueError(f"{item_label}.dest_stage is outside its column")
        if source_col == dest_col and record["source_stage"] == record["dest_stage"]:
            raise ValueError(f"{item_label} cannot connect the same stage to itself")
        if "phase" in record and record["phase"] not in {"V", "L"}:
            raise ValueError(f"{item_label}.phase must be V or L")
        _validate_flow_pair(record, item_label)
        if not any(key in record for key in ("phase", "flow", "duty", "temp", "temperature")):
            raise ValueError(f"{item_label} requires at least one of phase, flow, duty, temp, or temperature")
        if "duty" in record and _measurement_number(record["duty"]) is None:
            raise ValueError(f"{item_label}.duty must be finite")
        if "temp" in record and "temperature" in record:
            raise ValueError(f"{item_label} accepts only one of temp or temperature")
        for key in ("temp", "temperature"):
            if key in record and _measurement_number(record[key]) is None:
                raise ValueError(f"{item_label}.{key} must be a finite temperature measurement")
        pseudo = record.get("pseudo_stream")
        if pseudo is not None:
            if not isinstance(pseudo, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", pseudo) or len(pseudo) > 8:
                raise ValueError(f"{item_label}.pseudo_stream must be an Aspen ID of at most 8 characters")
            folded = pseudo.casefold()
            if folded in seen_pseudos:
                raise ValueError(f"{item_label}.pseudo_stream is duplicated")
            seen_pseudos.add(folded)
            if folded in external_stream_ids and folded not in output_streams:
                raise ValueError(f"{item_label}.pseudo_stream collides with an external stream")
        adjacency[source_col].add(dest_col)
        adjacency[dest_col].add(source_col)
    overlap = sorted(seen_products & seen_pseudos)
    if overlap:
        raise ValueError(f"MULTIFRAC pseudo_stream must not appear in PRODUCTS: {overlap}")
    unaccounted_outputs = sorted(output_streams - seen_products - seen_pseudos)
    if unaccounted_outputs:
        raise ValueError(
            "MULTIFRAC PRODUCTS and connected pseudo_stream outputs must exactly cover block outputs "
            f"(unaccounted={unaccounted_outputs})"
        )
    visited = {1}
    queue = [1]
    while queue:
        current = queue.pop()
        for neighbour in adjacency[current] - visited:
            visited.add(neighbour)
            queue.append(neighbour)
    if visited != set(by_index):
        raise ValueError("MULTIFRAC CONNECT_STREAMS graph must connect all columns")


def validate_parameters(
    block_type: str,
    parameters: Mapping[str, Any],
    *,
    components: set[str],
    stream_ids: set[str],
    output_streams: Sequence[str] = (),
    input_streams: Sequence[str] | None = None,
) -> None:
    """Validate the declarative contract for a Phase 3A block."""
    block_type = block_type.strip().upper()
    if block_type not in _NEW_BLOCK_TYPES:
        return
    label = f"{block_type} parameters"
    if not isinstance(parameters, Mapping):
        raise ValueError(f"{label} must be an object")
    normalized_parameters: dict[str, Any] = {}
    for key, value in parameters.items():
        name = str(key).strip().upper()
        if name in normalized_parameters:
            raise ValueError(f"{label} has duplicate parameter after case folding: {key}")
        normalized_parameters[name] = value
        if name not in PARAMETER_KEYS[block_type]:
            raise ValueError(f"{label} has unsupported parameter: {key}")
        if name in _MEASUREMENT_KEYS and _measurement_number(value) is None:
            raise ValueError(f"{label}.{name} must be a finite number or measurement")
    if block_type in {"PETROFRAC", "MULTIFRAC"}:
        parameters = normalized_parameters
        outputs = {str(stream).strip().casefold() for stream in output_streams}
        inputs = (
            {str(stream).strip().casefold() for stream in input_streams}
            if input_streams is not None else None
        )
        if block_type == "PETROFRAC":
            _validate_petrofrac(parameters, inputs, outputs)
        else:
            _validate_multifrac(parameters, inputs, outputs, {str(stream).strip().casefold() for stream in stream_ids})
        return
    if block_type == "DSTWU":
        required = {"LIGHTKEY", "RECOVL", "HEAVYKEY", "RECOVH", "PTOP", "PBOT"}
        missing = required - set(parameters)
        if missing:
            raise ValueError(f"{label} requires {', '.join(sorted(missing))}")
        if len(set(parameters) & {"NSTAGE", "RR"}) != 1:
            raise ValueError(f"{label} requires exactly one of NSTAGE or RR")
        if "NSTAGE" in parameters and (
            isinstance(parameters["NSTAGE"], bool)
            or not isinstance(parameters["NSTAGE"], int)
            or parameters["NSTAGE"] < 2
        ):
            raise ValueError("DSTWU NSTAGE must be an integer >= 2")
        if "RR" in parameters:
            reflux = _measurement_number(parameters["RR"])
            if reflux is None or reflux == 0 or -1 <= reflux < 0:
                raise ValueError("DSTWU RR must be > 0 or < -1")
        light = parameters["LIGHTKEY"]
        heavy = parameters["HEAVYKEY"]
        if not isinstance(light, str) or light.casefold() not in components:
            raise ValueError("DSTWU LIGHTKEY must reference a declared component")
        if not isinstance(heavy, str) or heavy.casefold() not in components:
            raise ValueError("DSTWU HEAVYKEY must reference a declared component")
        if light.casefold() == heavy.casefold():
            raise ValueError("DSTWU LIGHTKEY and HEAVYKEY must differ")
        recover_l = _measurement_number(parameters["RECOVL"])
        recover_h = _measurement_number(parameters["RECOVH"])
        if recover_l is None or not 0 < recover_l < 1:
            raise ValueError("DSTWU RECOVL must be between 0 and 1")
        if recover_h is None or not 0 <= recover_h < recover_l:
            raise ValueError("DSTWU RECOVH must satisfy 0 <= RECOVH < RECOVL")
    elif block_type == "DISTL":
        d_over_f = parameters.get("D:F", parameters.get("D_OVER_F"))
        if "D:F" in parameters and "D_OVER_F" in parameters:
            raise ValueError("DISTL accepts only one of D:F or D_OVER_F")
        required = {"NSTAGE", "FEED-LOC", "RR", "PTOP", "PBOT"}
        missing = required - set(parameters)
        if missing:
            raise ValueError(f"{label} requires {', '.join(sorted(missing))}")
        if d_over_f is None:
            raise ValueError("DISTL D:F is required")
        nstage = parameters["NSTAGE"]
        feed_loc = parameters["FEED-LOC"]
        if isinstance(nstage, bool) or not isinstance(nstage, int) or nstage < 3:
            raise ValueError("DISTL NSTAGE must be an integer >= 3")
        if isinstance(feed_loc, bool) or not isinstance(feed_loc, int) or not 1 < feed_loc < nstage:
            raise ValueError("DISTL FEED-LOC must satisfy 1 < FEED-LOC < NSTAGE")
        reflux = _measurement_number(parameters["RR"])
        if reflux is None or reflux <= 0:
            raise ValueError("DISTL RR must be > 0")
        ratio = _measurement_number(d_over_f)
        if ratio is None or not 0 < ratio < 1:
            raise ValueError("DISTL D:F must be between 0 and 1")
    elif block_type in {"RGIBBS", "REQUIL", "RYIELD"}:
        if "PRES" not in parameters or len(set(parameters) & {"TEMP", "DUTY"}) != 1:
            raise ValueError(f"{label} requires PRES and exactly one of TEMP or DUTY")
        _bounded(parameters, "PRES", 0.0)
        if block_type == "RGIBBS":
            if parameters.get("NPHASE", 1) not in {1, 2, 3}:
                raise ValueError("RGIBBS NPHASE must be 1, 2, or 3")
            if parameters.get("VALID-PHASES", "VAPOR-LIQUID") not in {
                "VAPOR-LIQUID", "VAPOR-ONLY", "LIQUID-ONLY", "VAPOR-LIQUID-LIQUID",
                "VAP-LIQ", "VAP-LIQ-LIQ",
            }:
                raise ValueError("RGIBBS VALID-PHASES is unsupported")
            inerts = parameters.get("INERTS", [])
            if isinstance(inerts, Mapping):
                _validate_mapping_keys(inerts, "RGIBBS INERTS")
                if any(not _number(value) or not 0 < value <= 1 for value in inerts.values()):
                    raise ValueError("RGIBBS INERTS fractions must be in (0, 1]")
                inerts = list(inerts)
            if not isinstance(inerts, list) or any(not isinstance(item, str) or item.casefold() not in components for item in inerts):
                raise ValueError("RGIBBS INERTS must contain declared components")
        elif block_type == "REQUIL":
            stoic = parameters.get("STOIC")
            if not isinstance(stoic, list) or not stoic:
                raise ValueError("REQUIL STOIC must be a non-empty reaction list")
            if "NREAC" in parameters:
                nreac = parameters["NREAC"]
                if isinstance(nreac, bool) or not isinstance(nreac, int) or nreac != len(stoic):
                    raise ValueError("REQUIL NREAC must be an integer equal to len(STOIC)")
            for reaction in stoic:
                if not isinstance(reaction, Mapping) or not reaction:
                    raise ValueError("REQUIL STOIC entries must be component/coefficient objects")
                for component, coefficient in reaction.items():
                    if not isinstance(component, str) or component.casefold() not in components:
                        raise ValueError(f"REQUIL STOIC has unknown component: {component}")
                    if not _number(coefficient) or coefficient == 0:
                        raise ValueError("REQUIL stoichiometric coefficients must be finite and non-zero")
                values = list(reaction.values())
                if not any(value < 0 for value in values) or not any(value > 0 for value in values):
                    raise ValueError("REQUIL reactions need reactants and products")
            approach = parameters.get("TEMP-APPROACH")
            if approach is not None:
                if isinstance(approach, list):
                    if len(approach) != len(stoic):
                        raise ValueError("REQUIL TEMP-APPROACH must match STOIC length")
                elif not isinstance(approach, Mapping) or not approach:
                    raise ValueError("REQUIL TEMP-APPROACH must be an object or list")
        else:
            yields = parameters.get("MASS-YIELD")
            if not isinstance(yields, Mapping) or not yields:
                raise ValueError("RYIELD MASS-YIELD must be a non-empty object")
            _validate_mapping_keys(yields, "RYIELD MASS-YIELD")
            for component, value in yields.items():
                if not isinstance(component, str) or component.casefold() not in components:
                    raise ValueError(f"RYIELD MASS-YIELD has unknown component: {component}")
                if not _number(value) or value < 0:
                    raise ValueError("RYIELD mass yields must be non-negative finite numbers")
            if not any(value > 0 for value in yields.values()):
                raise ValueError("RYIELD MASS-YIELD needs at least one positive yield")
            if abs(math.fsum(yields.values()) - 1.0) > 1e-6:
                raise ValueError("RYIELD MASS-YIELD must sum to 1 within 1e-6")
    elif block_type in {"PUMP", "COMPR"}:
        specs = [key for key in ("PRES", "DELP", "PRATIO", "POWER") if key in parameters]
        if len(specs) != 1:
            raise ValueError(f"{label} requires exactly one of PRES, DELP, PRATIO, POWER")
        _bounded(parameters, specs[0], 1.0 if specs[0] == "PRATIO" else 0.0)
        if block_type == "COMPR" and (
            not isinstance(parameters.get("TYPE", "ISENTROPIC"), str)
            or parameters.get("TYPE", "ISENTROPIC") not in {
                "ISENTROPIC", "POLYTROPIC", "ASME-ISENT", "GPSA-POLYT",
            }
        ):
            raise ValueError("COMPR TYPE is unsupported")
        for key in (("EFF", "DEFF") if block_type == "PUMP" else ("SEFF", "MEFF")):
            _bounded(parameters, key, 0.0, 1.0)
    elif block_type == "MCOMPR":
        if isinstance(parameters.get("NSTAGE"), bool) or not isinstance(parameters.get("NSTAGE"), int) or parameters["NSTAGE"] < 2:
            raise ValueError("MCOMPR NSTAGE must be an integer >= 2")
        if len(set(parameters) & {"PRES", "PRATIO"}) != 1:
            raise ValueError("MCOMPR requires exactly one of PRES or PRATIO")
        _bounded(parameters, "PRES", 0.0)
        _bounded(parameters, "PRATIO", 1.0)
        if (
            not isinstance(parameters.get("TYPE", "ISENTROPIC"), str)
            or parameters.get("TYPE", "ISENTROPIC") not in {"ISENTROPIC", "POLYTROPIC"}
        ):
            raise ValueError("MCOMPR TYPE is unsupported")
        for key in ("SEFF", "MEFF"):
            _bounded(parameters, key, 0.0, 1.0)
        if "COOLER-PDROP" in parameters and _measurement_number(parameters["COOLER-PDROP"]) < 0:
            raise ValueError("MCOMPR COOLER-PDROP must be non-negative")
    elif block_type == "VALVE":
        outlets = [key for key in ("P-OUT", "P-DROP", "PRES", "DELP") if key in parameters]
        if len(outlets) != 1:
            raise ValueError("VALVE requires exactly one outlet pressure or pressure drop")
        _bounded(parameters, outlets[0], 0.0)
        if (
            not isinstance(parameters.get("VALID-PHASES", "VAP-LIQ"), str)
            or parameters.get("VALID-PHASES", "VAP-LIQ") != "VAP-LIQ"
        ):
            raise ValueError("VALVE VALID-PHASES supports only VAP-LIQ; omit it for the V15 default")
    elif block_type == "FLASH3":
        if len(set(parameters) & {"TEMP", "PRES", "DUTY", "VFRAC"}) != 2:
            raise ValueError("FLASH3 requires exactly two independent thermodynamic specifications")
        if "VFRAC" in parameters and not 0 <= _measurement_number(parameters["VFRAC"]) <= 1:
            raise ValueError("FLASH3 VFRAC must be between 0 and 1")
    elif block_type == "DECANTER":
        if "PRES" not in parameters or len(set(parameters) & {"TEMP", "DUTY"}) != 1:
            raise ValueError("DECANTER requires PRES and exactly one of TEMP or DUTY")
        _bounded(parameters, "PRES", 0.0)
        _bounded(parameters, "L2-CUTOFF", 0.0, 1.0)
        if "L2-CUTOFF" in parameters and _measurement_number(parameters["L2-CUTOFF"]) == 0:
            raise ValueError("DECANTER L2-CUTOFF must be greater than zero")
        if "L2-COMPS" in parameters:
            comps = parameters["L2-COMPS"]
            if not isinstance(comps, list) or not comps or any(not isinstance(c, str) or c.casefold() not in components for c in comps):
                raise ValueError("DECANTER L2-COMPS must be a non-empty list of declared components")
    elif block_type in {"SEP", "SEP2"}:
        fracs = parameters.get("FRACS")
        if not isinstance(fracs, Mapping) or not fracs:
            raise ValueError(f"{block_type} FRACS must be a non-empty object")
        if block_type == "SEP":
            if not output_streams or len(fracs) > len(output_streams) - 1:
                raise ValueError("SEP must leave at least one outlet unspecified")
            totals: dict[str, float] = {}
            for outlet, values in fracs.items():
                if not isinstance(outlet, str):
                    raise ValueError("SEP FRACS outlet keys must be strings")
                if outlet.casefold() not in {item.casefold() for item in output_streams}:
                    raise ValueError(f"SEP FRACS references unknown outlet: {outlet}")
                if not isinstance(values, Mapping) or not values:
                    raise ValueError(f"SEP FRACS.{outlet} must be a non-empty component object")
                _validate_mapping_keys(values, f"SEP FRACS.{outlet}")
                for component, fraction in values.items():
                    if component.casefold() not in components:
                        raise ValueError(f"SEP FRACS has unknown component: {component}")
                    if not _number(fraction) or not 0 <= fraction <= 1:
                        raise ValueError("SEP component fractions must be between 0 and 1")
                    totals[component.casefold()] = totals.get(component.casefold(), 0.0) + fraction
            if any(value > 1.0 + 1e-12 for value in totals.values()):
                raise ValueError("SEP component fractions across specified outlets must not exceed 1")
        else:
            _validate_mapping_keys(fracs, "SEP2 FRACS")
            for component, fraction in fracs.items():
                if component.casefold() not in components:
                    raise ValueError(f"SEP2 FRACS has unknown component: {component}")
                if not _number(fraction) or not 0 <= fraction <= 1:
                    raise ValueError("SEP2 component fractions must be between 0 and 1")
    elif block_type == "MHEATX":
        streams = parameters.get("STREAMS")
        if not isinstance(streams, list) or not streams:
            raise ValueError("MHEATX STREAMS must be a non-empty list")
        unspecified = 0
        seen_channels: set[tuple[str, str, str]] = set()
        sides: set[str] = set()
        for record in streams:
            if not isinstance(record, Mapping) or set(record) - {"in", "out", "side", "TEMP", "DELT", "VFRAC", "DUTY", "PDROP"}:
                raise ValueError("MHEATX STREAMS entries have invalid fields")
            if not isinstance(record.get("side"), str) or record["side"] not in {"HOT", "COLD"}:
                raise ValueError("MHEATX STREAMS side must be HOT or COLD")
            if any(not isinstance(record.get(key), str) or record[key].casefold() not in stream_ids for key in ("in", "out")):
                raise ValueError("MHEATX STREAMS in/out must reference declared streams")
            if record["in"].casefold() == record["out"].casefold():
                raise ValueError("MHEATX channel input and output must differ")
            channel = (record["in"].casefold(), record["out"].casefold(), record["side"])
            if channel in seen_channels:
                raise ValueError("MHEATX STREAMS contains a duplicate channel")
            seen_channels.add(channel)
            sides.add(record["side"])
            if not set(record) & {"TEMP", "DELT", "VFRAC", "DUTY"}:
                unspecified += 1
            for key in ("TEMP", "DELT", "VFRAC", "DUTY", "PDROP"):
                if key in record and _measurement_number(record[key]) is None:
                    raise ValueError(f"MHEATX {key} must be a finite number or measurement")
            if "VFRAC" in record and not 0 <= _measurement_number(record["VFRAC"]) <= 1:
                raise ValueError("MHEATX VFRAC must be between 0 and 1")
            if "PDROP" in record and _measurement_number(record["PDROP"]) < 0:
                raise ValueError("MHEATX PDROP must be non-negative")
        if sides != {"HOT", "COLD"}:
            raise ValueError("MHEATX requires at least one HOT and one COLD channel")
        if unspecified != 1:
            raise ValueError("MHEATX requires exactly one channel without a thermodynamic outlet specification")
        _bounded(parameters, "MIN-TAPP", 0.0)
