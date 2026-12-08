"""Public dictionary shapes for process specifications and connection diagnostics."""

from typing import Any, Literal, TypedDict


class MeasurementDict(TypedDict):
    value: int | float
    unit: str


class _ComponentIdentity(TypedDict):
    id: str
    name: str


class ComponentObjectDict(_ComponentIdentity, total=False):
    type: str


ComponentEntry = str | ComponentObjectDict


class _StreamIdentity(TypedDict):
    id: str


CompositionBasis = Literal[
    "MOLE-FRAC", "MOLE-FLOW", "MASS-FRAC", "MASS-FLOW", "STDVOL-FRAC", "STDVOL-FLOW",
]


class StreamSpecDict(_StreamIdentity, total=False):
    role: str
    temperature: MeasurementDict
    pressure: MeasurementDict
    flow: MeasurementDict
    composition: dict[str, int | float]
    composition_basis: CompositionBasis


class PseudocomponentSpecDict(TypedDict, total=False):
    id: str
    nbp: int | float | MeasurementDict
    mw: int | float
    api: int | float
    sg: int | float


class AssayPointDict(TypedDict, total=False):
    pct: int | float
    temp: int | float | MeasurementDict
    temperature: int | float | MeasurementDict
    api: int | float
    value: int | float


class CutRangesDict(TypedDict, total=False):
    lower_temp: int | float | MeasurementDict
    upper_temp: int | float | MeasurementDict
    increment: int | float | MeasurementDict


class AssaySpecDict(TypedDict, total=False):
    id: str
    curve_type: Literal["TBPLV", "D86", "TBPWT"]
    api: int | float
    sg: int | float
    distillation_curve: list[AssayPointDict]
    api_curve: list[AssayPointDict]
    light_ends: dict[str, int | float]
    cut_ranges: CutRangesDict | list[CutRangesDict]


class AssayBlendSpecDict(TypedDict, total=False):
    id: str
    assays: dict[str, int | float]
    cut_ranges: CutRangesDict | list[CutRangesDict]


FlowBasis = Literal["MOLE", "MASS", "STDVOL"]
ProductPhase = Literal["V", "L", "W", "TL"]


class PetroFracFeedSpecDict(TypedDict):
    stream: str
    stage: int
    convention: Literal["ON-STAGE", "FURNACE", "ABOVE-STAGE"]


class PetroFracProductSpecDict(TypedDict, total=False):
    stream: str
    stage: int
    phase: ProductPhase
    flow: int | float | MeasurementDict
    flow_basis: FlowBasis


class PetroFracPressureSpecDict(TypedDict, total=False):
    stage: int
    value: int | float | MeasurementDict
    unit: str


class PetroFracPumparoundSpecDict(TypedDict, total=False):
    id: str
    draw_stage: int
    return_stage: int
    flow: int | float | MeasurementDict
    flow_basis: FlowBasis
    duty: int | float | MeasurementDict
    temp: int | float | MeasurementDict
    temperature: int | float | MeasurementDict


class PetroFracStripperSpecDict(TypedDict, total=False):
    id: str
    nstages: int
    liquid_draw_stage: int
    vapor_return_stage: int
    product_stream: str
    bottoms_flow: int | float | MeasurementDict
    flow_basis: FlowBasis
    steam_stream: str
    liquid_return_stage: int


class PetroFracDesignSpecDict(TypedDict, total=False):
    id: int | str
    type: Literal["TEMP", "STDVOL-FLOW", "MOLE-FLOW", "MASS-FLOW", "D86T"]
    value: int | float | MeasurementDict
    stage: int
    stream: str
    pct: int | float
    vary_type: Literal["PA-DUTY", "PA-TEMP", "FURNACE-DUTY", "PROD-FLOW"]
    vary_target: str


class MultiFracColumnSpecDict(TypedDict, total=False):
    index: int
    nstages: int
    condenser: Literal["NONE", "TOTAL", "PARTIAL-V", "PARTIAL-VL"]
    reboiler: Literal["NONE", "KETTLE", "THERMOSYPHON"]
    pressure: list[PetroFracPressureSpecDict]
    rr: int | float
    distillate_rate: int | float | MeasurementDict
    bottoms_rate: int | float | MeasurementDict
    condenser_duty: int | float | MeasurementDict
    reboiler_duty: int | float | MeasurementDict


class MultiFracFeedSpecDict(TypedDict):
    stream: str
    column: int
    stage: int
    convention: Literal["ON-STAGE", "ABOVE-STAGE"]


class MultiFracProductSpecDict(TypedDict, total=False):
    stream: str
    column: int
    stage: int
    phase: ProductPhase
    flow: int | float | MeasurementDict
    flow_basis: FlowBasis


class MultiFracConnectSpecDict(TypedDict, total=False):
    id: int
    source_col: int
    source_stage: int
    dest_col: int
    dest_stage: int
    phase: Literal["V", "L"]
    flow: int | float | MeasurementDict
    flow_basis: FlowBasis
    duty: int | float | MeasurementDict
    temp: int | float | MeasurementDict
    temperature: int | float | MeasurementDict
    pseudo_stream: str


ConnectionSpecDict = TypedDict("ConnectionSpecDict", {"from": str, "to": str})


class _ResultAssertion(TypedDict):
    path: str
    unit: str
    comparator: str
    value: int | float
    tolerance: int | float
    required: bool


class ResultAssertionDict(_ResultAssertion, total=False):
    streams: dict[str, str]


class _BlockIdentity(TypedDict):
    id: str
    type: str


class BlockSpecDict(_BlockIdentity, total=False):
    parameters: dict[str, Any]
    outputs: dict[str, ResultAssertionDict]
    property_method: str


class _RecycleSettings(TypedDict):
    tears: list[str]
    method: str
    max_iterations: int
    tolerance: int | float


class RecycleSpecDict(_RecycleSettings, total=False):
    id: str
    reconcile: bool


class _DesignSpecDefine(TypedDict):
    name: str
    type: str
    stream: str
    substream: str


class DesignSpecDefineDict(_DesignSpecDefine, total=False):
    component: str


class _DesignSpecVary(TypedDict):
    kind: Literal["BLOCK-VAR", "STREAM-VAR"]
    variable: str


class DesignSpecVaryDict(_DesignSpecVary, total=False):
    block: str
    stream: str
    substream: str
    sentence: str
    id1: str


class _DesignSpecLimits(TypedDict):
    lower: int | float
    upper: int | float


class DesignSpecDict(TypedDict):
    id: str
    defines: list[DesignSpecDefineDict]
    expression: str
    target: int | float
    tolerance: int | float
    vary: DesignSpecVaryDict
    limits: list[int | float] | _DesignSpecLimits
    residual: ResultAssertionDict


class _ProcessSpec(TypedDict):
    name: str
    property_method: str
    components: list[ComponentEntry]
    streams: list[StreamSpecDict]
    blocks: list[BlockSpecDict]


class CalculatorDefineDict(TypedDict, total=False):
    name: str
    mode: Literal["READ", "WRITE"]
    kind: Literal["STREAM-VAR", "MOLE-FLOW", "MASS-FLOW", "BLOCK-VAR"]
    stream: str
    substream: str
    variable: str
    component: str
    block: str
    sentence: str
    id1: str


class CalculatorSpecDict(TypedDict, total=False):
    id: str
    defines: list[CalculatorDefineDict]
    fortran_lines: list[str]
    execute: dict[str, str]


class ProcessSpecDict(_ProcessSpec, total=False):
    connections: list[ConnectionSpecDict]
    results: list[ResultAssertionDict]
    assumptions: list[str]
    authorization: dict[str, bool] | None
    reactions: list[dict[str, Any]]
    pseudocomponents: list[PseudocomponentSpecDict]
    assays: list[AssaySpecDict]
    assay_blends: list[AssayBlendSpecDict]
    henry_components: list[str] | dict[str, Any]
    chemistry: str | dict[str, Any]
    property_options: dict[str, Any]
    design_specs: list[DesignSpecDict]
    recycle: RecycleSpecDict | None
    recycles: list[RecycleSpecDict]
    calculators: list[CalculatorSpecDict]
    rplug_backend: Literal["auto", "golden_bkp", "inp"]


class _PythonInfo(TypedDict):
    executable: str
    version: str
    platform: str


class _ImportStatus(TypedDict):
    importable: bool


class _Pywin32Info(_ImportStatus, total=False):
    detail: str


class DiagnoseReportDict(TypedDict):
    timestamp: str
    python: _PythonInfo
    pywin32: _Pywin32Info
    com_registration: dict[str, Any]
    aspen_install_dirs: list[str]
    leftover_aspen_processes: list[dict[str, Any]]
    verdict: Literal["READY", "NOT_READY"]
    problems: list[str]
    note: str


class PropertyCandidateDict(TypedDict):
    method: str
    rationale: str
    required_settings: list[str]
    warnings: list[str]


class RuleMatchDict(TypedDict):
    rule_id: str
    text: str
    blocks: list[str]
    topics: list[str]
    group_id: str
    source_path: str
    source_paths: list[str]
    title: str
    score: float
    kind: str


class PropertyRecommendationDict(TypedDict):
    components: list[str]
    family: str
    recommended_method: str
    candidates: list[PropertyCandidateDict]
    required_settings: list[str]
    warnings: list[str]
    evidence: list[RuleMatchDict]
    conditions: dict[str, Any]


class CaseMatchDict(TypedDict):
    id: str
    name: str
    title: str
    category: str
    relative_path: str
    components: list[str]
    property_method: str
    models: list[str]
    reusable_parts: list[str]
    do_not_copy: list[str]
    score: float
    kind: str
    source_path: str


class EngineeringWarningDict(TypedDict):
    severity: Literal["HIGH", "MEDIUM", "INFO"]
    code: str
    message: str
    evidence: list[RuleMatchDict]


class PropertyCheckDict(TypedDict):
    selected_method: str
    recommended_method: str
    family: str
    compatible: bool
    required_settings: list[str]
    candidates: list[PropertyCandidateDict]
    conditions: dict[str, Any]


class BlockPitfallDict(TypedDict):
    block_id: str
    block_type: str
    tips: list[str]
    matched_rules: list[RuleMatchDict]


class TopologyCheckDict(TypedDict, total=False):
    status: str
    code: str
    message: str
    components: list[str]


class EngineeringAdvisoryDict(TypedDict):
    warnings: list[EngineeringWarningDict]
    property_check: PropertyCheckDict
    block_pitfalls: list[BlockPitfallDict]
    topology_checks: list[TopologyCheckDict]
    matched_rules: list[RuleMatchDict]
    reference_cases: list[CaseMatchDict]
