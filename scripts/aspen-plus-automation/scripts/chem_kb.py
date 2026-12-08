"""Offline ChemKB hybrid retrieval and pre-build engineering advisory engine."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata

from block_registry import (
    ACTIVITY_METHODS as _BLOCK_ACTIVITY_METHODS,
    LEGAL_PROPERTY_METHODS,
    PETROLEUM_EOS_METHODS,
)
from spec_types import (
    CaseMatchDict,
    EngineeringAdvisoryDict,
    PropertyRecommendationDict,
    RuleMatchDict,
)


SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
BUNDLE_PATH = SKILL_ROOT / "assets" / "kb" / "chem_kb_bundle.json"
REFERENCES_ROOT = SKILL_ROOT / "references"

COMPONENT_ALIASES: dict[str, tuple[str, ...]] = {
    "WATER": ("H2O", "WATER", "AQUEOUS", "水"),
    "METHANOL": ("CH3OH", "METHANOL", "MEOH", "甲醇"),
    "ETHANOL": ("C2H5OH", "ETHANOL", "ETOH", "乙醇"),
    "CO2": ("CO2", "CARBON-DIOXIDE", "二氧化碳"),
    "H2": ("H2", "HYDROGEN", "氢气"),
    "CO": ("CO", "CARBON-MONOXIDE", "一氧化碳"),
    "N2": ("N2", "NITROGEN", "氮气"),
    "O2": ("O2", "OXYGEN", "氧气"),
    "CH4": ("CH4", "METHANE", "甲烷"),
    "NH3": ("NH3", "AMMONIA", "氨"),
    "H2S": ("H2S", "HYDROGEN-SULFIDE", "硫化氢"),
    "MEA": ("MEA", "MONOETHANOLAMINE", "乙醇胺"),
    "DEA": ("DEA", "DIETHANOLAMINE", "二乙醇胺"),
    "MDEA": ("MDEA", "METHYLDIETHANOLAMINE", "甲基二乙醇胺"),
    "ACETIC-ACID": ("ACETIC-ACID", "HOAC", "CH3COOH", "乙酸", "醋酸"),
    "FORMIC-ACID": ("FORMIC-ACID", "HCOOH", "甲酸"),
    "ACRYLIC-ACID": ("ACRYLIC-ACID", "PROPENOIC-ACID", "丙烯酸"),
    "HF": ("HF", "HYDROGEN-FLUORIDE", "氟化氢"),
    "BENZENE": ("BENZENE", "C6H6", "苯"),
    "TOLUENE": ("TOLUENE", "METHYLBENZENE", "甲苯"),
    "XYLENE": ("XYLENE", "XYLENES", "二甲苯"),
    "ETHYLBENZENE": ("ETHYLBENZENE", "EB", "乙苯"),
    "STYRENE": ("STYRENE", "VINYLBENZENE", "苯乙烯"),
    "PROPYLENE": ("PROPYLENE", "PROPENE", "丙烯"),
    "PROPANE": ("PROPANE", "丙烷"),
    "DME": ("DME", "DIMETHYL-ETHER", "二甲醚"),
    "CYCLOHEXANE": ("CYCLOHEXANE", "C6H12", "环己烷"),
    "1-BUTANOL": ("1-BUTANOL", "N-BUTANOL", "BUTANOL", "正丁醇"),
    "1-PROPANOL": ("1-PROPANOL", "N-PROPANOL", "PROPANOL", "PROPYL-ALCOHOL", "正丙醇"),
    "2-PROPANOL": ("2-PROPANOL", "ISOPROPANOL", "ISOPROPYL-ALCOHOL", "IPA", "异丙醇"),
    "PHENOL": ("PHENOL", "CARBOLIC-ACID", "苯酚"),
    "CHLOROFORM": ("CHLOROFORM", "TRICHLOROMETHANE", "三氯甲烷"),
    "ETHYLENE-GLYCOL": ("ETHYLENE-GLYCOL", "1,2-ETHANEDIOL", "EG", "乙二醇"),
    "METHYL-LACTATE": ("METHYL-LACTATE", "METHYL-2-HYDROXYPROPANOATE", "乳酸甲酯"),
    "FURFURAL": ("FURFURAL", "FURFURALDEHYDE", "糠醛"),
    "DMSO": ("DMSO", "DIMETHYL-SULFOXIDE", "二甲亚砜"),
    "DMF": ("DMF", "DIMETHYLFORMAMIDE", "N,N-DIMETHYLFORMAMIDE", "二甲基甲酰胺"),
    "NMP": ("NMP", "N-METHYL-2-PYRROLIDONE", "N-METHYLPYRROLIDONE", "N-甲基吡咯烷酮"),
    "ACETONE": ("ACETONE", "DIMETHYL-KETONE", "丙酮"),
    "ETHYL-ACETATE": ("ETHYL-ACETATE", "ETHYLACETATE", "EA", "乙酸乙酯"),
}
_ALIAS_LOOKUP = {
    re.sub(r"[^A-Z0-9\u3400-\u9fff]", "", alias.upper()): canonical
    for canonical, aliases in COMPONENT_ALIASES.items()
    for alias in aliases
}
_LIGHT_GASES = {"H2", "N2", "CO", "CH4", "O2", "CO2"}
_SYNGAS_GASES = {"CO", "H2", "CH4", "N2", "CO2"}
_SYNGAS_PRODUCTS = {"METHANOL", "DME", "WATER", "ETHANOL"}
_INERT_GASES = {"N2", "O2", "AR", "HE", "NE"}
_IMMISCIBLE_ORGANICS = {
    "BENZENE", "TOLUENE", "XYLENE", "ETHYLBENZENE", "STYRENE",
    "CYCLOHEXANE", "1-BUTANOL", "PROPANE", "PROPYLENE",
}
_POLAR_SOLVENTS = {
    "WATER", "METHANOL", "ETHANOL", "MEA", "DEA", "MDEA", "NH3",
    "ACETIC-ACID", "FORMIC-ACID", "ACRYLIC-ACID", "ACETONE", "ETHYL-ACETATE", "DME",
    "1-PROPANOL", "2-PROPANOL", "PHENOL", "CHLOROFORM", "ETHYLENE-GLYCOL",
    "METHYL-LACTATE", "FURFURAL", "DMSO", "DMF", "NMP",
}
_ACID_GASES = {"ACETIC-ACID", "FORMIC-ACID", "ACRYLIC-ACID", "HF"}
_AMINES = {"MEA", "DEA", "MDEA"}
_SEPARATION_BLOCKS = {"RADFRAC", "PETROFRAC", "MULTIFRAC", "FLASH2", "FLASH3", "DECANTER"}
_REACTION_BLOCKS = {"RPLUG", "RCSTR", "RSTOIC", "HEATER"}
_LIQUID_PORTS = {"LIQ", "L", "BOT", "BOTTOMS", "OUT2"}
_GAS_PORTS = {"VAP", "VDIST", "V"}
_CUBIC_METHODS = set(PETROLEUM_EOS_METHODS)
_ACTIVITY_METHODS = {"NRTL", "NRTL-RK", "UNIQUAC", "UNIQ-RK", "UNIFAC", "UNIFAC-LL", "WILSON"}
_ELECTROLYTE_METHODS = {"ELECNRTL", "ENRTL-RK", "ENRTL-HF", "PITZER"}
_STOPWORDS = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "is", "are"}
_TERM_SYNONYMS = {
    "吸收": "absorption", "塔": "column", "压降": "pressure drop", "循环": "recycle",
    "收敛": "convergence", "精馏": "distillation", "物性": "properties", "液液": "liquid liquid",
    "电解质": "electrolyte", "亨利": "henry", "分相": "phase split", "设计规定": "design spec",
    "反应器": "reactor", "换热": "heat exchange", "闪蒸": "flash", "排放": "purge",
}


_COMPACT_RE = re.compile(r"[^A-Z0-9\u3400-\u9fff]")
_WORD_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")


@lru_cache(maxsize=8192)
def _compact(value: str) -> str:
    return _COMPACT_RE.sub("", unicodedata.normalize("NFKC", value).upper())


def canonical_component(value: str) -> str:
    return _ALIAS_LOOKUP.get(_compact(value), value.strip().upper())


def canonical_components(values: Sequence[str]) -> list[str]:
    return sorted({canonical_component(value) for value in values if isinstance(value, str) and value.strip()})


def _tokenize(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    for source, target in _TERM_SYNONYMS.items():
        normalized = normalized.replace(source, target)
    tokens: list[str] = []
    for match in _WORD_RE.finditer(normalized):
        token = match.group(0)
        if token in _STOPWORDS:
            continue
        tokens.append(token)
        canonical = _ALIAS_LOOKUP.get(_compact(token))
        if canonical:
            tokens.append(canonical.casefold())
        tokens.extend(part for part in re.split(r"[-_]", token) if part and part not in _STOPWORDS)
    for match in _CJK_RE.finditer(normalized):
        segment = match.group(0)
        if len(segment) == 1:
            tokens.append(segment)
        else:
            tokens.extend(segment[index:index + 2] for index in range(len(segment) - 1))
            if len(segment) <= 6:
                tokens.append(segment)
    return tokens


def _contains_text(text: str, value: str) -> bool:
    return re.search(rf"(?<![A-Z0-9_-]){re.escape(value)}(?![A-Z0-9_-])", text, re.IGNORECASE) is not None


def _normalise_models(values: Sequence[str], block_types: set[str]) -> list[str]:
    text = " ".join(str(value) for value in values).upper()
    words = set(re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", text))
    return sorted(block_types & words)


def _strip_code_blocks(text: str) -> str:
    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        opening = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence is None and opening:
            fence = opening.group(1)[0]
            continue
        if fence is not None:
            if re.match(rf"^\s*{re.escape(fence)}{{3,}}\s*$", line):
                fence = None
            continue
        lines.append(line)
    return "\n".join(lines)


def _reference_sections(root: Path = REFERENCES_ROOT) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    root = Path(root)
    if not root.is_dir():
        return sections
    for path in sorted(root.rglob("*.md"), key=lambda item: item.as_posix()):
        text = _strip_code_blocks(path.read_text(encoding="utf-8-sig"))
        source_path = path.relative_to(root.parent).as_posix()
        heading = path.stem
        buffer: list[str] = []
        index = 0

        def flush() -> None:
            nonlocal buffer, index
            body = "\n".join(buffer).strip()
            if body:
                identifier = "reference-" + re.sub(r"[^a-z0-9]+", "-", source_path.casefold()).strip("-")
                identifier += f"-{index}"
                sections.append({
                    "id": identifier,
                    "title": heading,
                    "text": body,
                    "source_path": source_path,
                    "kind": "reference",
                })
            index += 1
            buffer = []

        for line in text.splitlines():
            match = re.match(r"^##\s+(.+?)\s*$", line)
            if match:
                flush()
                heading = match.group(1).strip()
            else:
                buffer.append(line)
        flush()
    return sections


class _BM25:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = documents
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.lengths: list[int] = []
        for index, document in enumerate(documents):
            tokens = document["tokens"] if "tokens" in document else _tokenize(document["search_text"])
            self.lengths.append(len(tokens))
            for token, count in Counter(tokens).items():
                self.postings[token].append((index, count))
        self.average_length = sum(self.lengths) / max(1, len(self.lengths))
        self.idf = {
            token: math.log(1 + (len(documents) - len(entries) + 0.5) / (len(entries) + 0.5))
            for token, entries in self.postings.items()
        }

    def rank(self, query: str) -> list[tuple[float, int]]:
        terms = set(_tokenize(query))
        scores: dict[int, float] = defaultdict(float)
        for term in terms:
            entries = self.postings.get(term, ())
            if not entries:
                continue
            idf = self.idf[term]
            for index, frequency in entries:
                length = self.lengths[index]
                denominator = frequency + 1.5 * (0.25 + 0.75 * length / max(1.0, self.average_length))
                scores[index] += idf * frequency * 2.5 / denominator
        normalized = unicodedata.normalize("NFKC", query).casefold().strip()
        if normalized:
            for index, document in enumerate(self.documents):
                if normalized in document["search_text"].casefold():
                    scores[index] += 2.0
        return sorted(((score, index) for index, score in scores.items()), key=lambda item: (-item[0], item[1]))


class ChemKB:
    """In-memory deterministic knowledge index shared by source and portable installs."""

    def __init__(self, bundle_path: Path = BUNDLE_PATH, references_root: Path = REFERENCES_ROOT) -> None:
        self.bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))
        self.rules = self.bundle.get("rules", [])
        self.reusable_cases = self.bundle.get("reusable_cases", [])
        self.example_catalog = self.bundle.get("example_catalog", [])
        self.block_stats = self.bundle.get("block_stats", [])
        self.block_types = {item["block_type"] for item in self.block_stats}
        rule_documents = []
        for rule in self.rules:
            document = {
                "id": rule["rule_id"],
                "title": " ".join(rule.get("topics", [])),
                "text": rule["text"],
                "search_text": f"{' '.join(rule.get('topics', []))} {rule['text']} {rule.get('group_id', '')} {' '.join(rule.get('blocks', []))}",
                "kind": "rule",
                "record": rule,
            }
            if "tokens" in rule:
                document["tokens"] = rule["tokens"]
            rule_documents.append(document)
        reference_documents = []
        precompiled = {item["id"]: item for item in self.bundle.get("reference_index", [])}
        local_sections = _reference_sections(Path(references_root))
        local_ids = {section["id"] for section in local_sections}
        local_paths = {section["source_path"].casefold() for section in local_sections}
        for section in local_sections:
            section["search_text"] = f"{section['title']} {section['title']} {section['text']}"
            cached = precompiled.get(section["id"])
            text_hash = hashlib.sha256(section["text"].encode("utf-8")).hexdigest()
            if cached and cached.get("text_sha256") == text_hash:
                section["blocks"] = cached.get("blocks", [])
            else:
                tokens = set(_tokenize(section["search_text"]))
                section["blocks"] = sorted(block for block in self.block_types if block.casefold() in tokens)
            reference_documents.append(section)
        for cached in sorted(precompiled.values(), key=lambda item: item["id"]):
            if cached["id"] in local_ids or str(cached.get("source_path", "")).casefold() in local_paths:
                continue
            snippet = str(cached.get("snippet", ""))
            title = cached.get("title", "")
            reference_documents.append({
                "id": cached["id"],
                "title": title,
                "text": snippet,
                "search_text": f"{title} {title} {snippet}",
                "source_path": cached.get("source_path", ""),
                "blocks": list(cached.get("blocks", [])),
                "kind": "reference",
            })
        self.rule_documents = rule_documents
        self.reference_documents = reference_documents
        self.rule_index = _BM25(rule_documents)
        self.reference_index = _BM25(reference_documents)
        case_documents = []
        for case in self.reusable_cases:
            case_documents.append(self._case_document(case, "reusable_case", self.block_types))
        for case in self.example_catalog:
            case_documents.append(self._case_document(case, "example", self.block_types))
        self.case_documents = case_documents
        self.case_index = _BM25(case_documents)

    @staticmethod
    def _case_document(case: dict[str, Any], kind: str, block_types: set[str]) -> dict[str, Any]:
        components = case.get("components", [])
        models = _normalise_models(case.get("models", case.get("equipment_and_models", [])), block_types)
        title = case.get("title", case.get("id", ""))
        keywords = case.get("keywords", [])
        text = " ".join([title, case.get("category", ""), case.get("property_method", ""), *components, *models, *keywords])
        if kind == "reusable_case":
            text += " " + " ".join(case.get("reusable_parts", []) + case.get("do_not_copy", []))
        document = {"id": case["id"], "title": title, "text": text, "search_text": f"{title} {title} {text}", "kind": kind, "record": case}
        if "tokens" in case:
            document["tokens"] = case["tokens"]
        return document

    @staticmethod
    def _rule_result(document: dict[str, Any], score: float) -> RuleMatchDict:
        record = document["record"]
        return {
            "rule_id": record["rule_id"],
            "text": record["text"],
            "blocks": list(record.get("blocks", [])),
            "topics": list(record.get("topics", [])),
            "group_id": record.get("group_id", ""),
            "source_path": record.get("source_path", ""),
            "source_paths": list(record.get("source_paths", [record.get("source_path", "")])),
            "title": document["title"],
            "score": round(score, 6),
            "kind": document["kind"],
        }

    @staticmethod
    def _reference_result(document: dict[str, Any], score: float) -> RuleMatchDict:
        return {
            "rule_id": document["id"],
            "text": document["text"],
            "blocks": list(document.get("blocks", [])),
            "topics": [document["title"]],
            "group_id": "references",
            "source_path": document["source_path"],
            "source_paths": [document["source_path"]],
            "title": document["title"],
            "score": round(score, 6),
            "kind": "reference",
        }

    def search_rules(
        self, *, query: str = "", block_type: str | None = None,
        topic: str | None = None, top_k: int = 8,
    ) -> list[RuleMatchDict]:
        if top_k < 0:
            raise ValueError("top_k must be non-negative")
        if top_k == 0:
            return []
        block = block_type.strip().upper() if block_type else None
        topic_key = topic.strip().casefold() if topic else None
        rule_rank = self.rule_index.rank(query) if query.strip() else [(0.0, index) for index in range(len(self.rule_documents))]
        reference_rank = self.reference_index.rank(query) if query.strip() else [(0.0, index) for index in range(len(self.reference_documents))]
        rules: list[tuple[float, int]] = []
        references: list[tuple[float, int]] = []
        for score, index in rule_rank:
            document = self.rule_documents[index]
            if block and block not in document["record"].get("blocks", []):
                continue
            if topic_key and not any(topic_key in value.casefold() for value in document["record"].get("topics", [])):
                continue
            if not query.strip() or score > 0:
                rules.append((score, index))
        for score, index in reference_rank:
            document = self.reference_documents[index]
            if block and block not in document.get("blocks", []):
                continue
            if topic_key and topic_key not in f"{document['title']} {document['source_path']}".casefold():
                continue
            if not query.strip() or score > 0:
                references.append((score, index))
        selected: list[tuple[float, int, str]] = []
        if query.strip():
            rule_slots = min(len(rules), max(1, math.ceil(top_k * 0.6)))
            reference_slots = min(len(references), max(1, top_k - rule_slots))
            selected.extend((score, index, "rule") for score, index in rules[:rule_slots])
            selected.extend((score, index, "reference") for score, index in references[:reference_slots])
            selected.extend((score, index, "rule") for score, index in rules[rule_slots:])
            selected.extend((score, index, "reference") for score, index in references[reference_slots:])
        else:
            selected.extend((score, index, "rule") for score, index in rules)
            selected.extend((score, index, "reference") for score, index in references)
        results: list[RuleMatchDict] = []
        for score, index, kind in selected[:top_k]:
            document = self.rule_documents[index] if kind == "rule" else self.reference_documents[index]
            results.append(self._rule_result(document, score) if kind == "rule" else self._reference_result(document, score))
        return results

    def search_cases(
        self, *, components: Sequence[str] = (), blocks: Sequence[str] = (),
        query: str = "", top_k: int = 5,
    ) -> list[CaseMatchDict]:
        if top_k < 0:
            raise ValueError("top_k must be non-negative")
        if top_k == 0:
            return []
        wanted_components = set(canonical_components(components))
        wanted_blocks = {block.strip().upper() for block in blocks if block.strip()}
        ranked = self.case_index.rank(query) if query.strip() else [(0.0, index) for index in range(len(self.case_documents))]
        has_filter = bool(query.strip() or wanted_components or wanted_blocks)
        results: list[tuple[float, int]] = []
        for text_score, index in ranked:
            document = self.case_documents[index]
            case = document["record"]
            case_components = set(canonical_components(case.get("components", [])))
            case_models = set(_normalise_models(case.get("models", case.get("equipment_and_models", [])), self.block_types))
            component_score = 12.0 * len(wanted_components & case_components)
            component_score += 4.0 * len(wanted_components & case_components) / max(1, len(wanted_components | case_components))
            block_score = 5.0 * len(wanted_blocks & case_models)
            relevance = text_score + component_score + block_score
            if not has_filter:
                score = 20.0 if document["kind"] == "reusable_case" else 0.0
            elif relevance > 0:
                score = relevance + (2.0 if document["kind"] == "reusable_case" else 0.0)
            else:
                continue
            results.append((score, index))
        results.sort(key=lambda item: (-item[0], self.case_documents[item[1]]["id"]))
        matches: list[CaseMatchDict] = []
        for score, index in results[:top_k]:
            document = self.case_documents[index]
            case = document["record"]
            matches.append({
                "id": case["id"],
                "name": case.get("name", case.get("title", case["id"])),
                "title": case.get("title", case.get("id", "")),
                "category": case.get("category", "reviewed"),
                "relative_path": case.get("relative_path", case.get("source_relative_path", "")),
                "components": list(case.get("components", [])),
                "property_method": case.get("property_method", ""),
                "models": _normalise_models(case.get("models", case.get("equipment_and_models", [])), self.block_types),
                "reusable_parts": list(case.get("reusable_parts", [])),
                "do_not_copy": list(case.get("do_not_copy", [])),
                "score": round(score, 6),
                "kind": document["kind"],
                "source_path": case.get("relative_path", case.get("source_relative_path", "")),
            })
        return matches

    def recommend_property_method(
        self, components: Sequence[str], *, temp_c_range: tuple[float, float] | None = None,
        pres_bar_range: tuple[float, float] | None = None, phases: Sequence[str] | None = None,
        petroleum_fraction: bool = False,
    ) -> PropertyRecommendationDict:
        return self._recommend_property_method(
            components, temp_c_range=temp_c_range, pres_bar_range=pres_bar_range,
            phases=phases, block_types=(), petroleum_fraction=petroleum_fraction,
        )

    def _recommend_property_method(
        self, components: Sequence[str], *, temp_c_range: tuple[float, float] | None,
        pres_bar_range: tuple[float, float] | None, phases: Sequence[str] | None,
        block_types: Sequence[str], petroleum_fraction: bool = False,
    ) -> PropertyRecommendationDict:
        normalized = canonical_components(components)
        if not normalized:
            raise ValueError("at least one component is required")
        temperature = _validated_range(temp_c_range, "temp_c_range")
        pressure = _validated_range(pres_bar_range, "pres_bar_range")
        component_set = set(normalized)
        blocks = {block.strip().upper() for block in block_types if block.strip()}
        phase_set = {phase.strip().upper().replace("-", "") for phase in phases or []}
        vapor_only = bool(phase_set) and phase_set <= {"V", "VAPOR"}
        lle = bool(phase_set & {"LL", "LLE", "VLL", "VAPORLIQLIQ"})
        separation = bool(blocks & _SEPARATION_BLOCKS)
        hot_gas = temperature is not None and temperature[0] >= 180.0 and not separation
        aqueous_hf = "HF" in component_set and "WATER" in component_set
        acid_water = "WATER" in component_set and "NH3" in component_set and bool(component_set & {"H2S", "CO2"})
        electrolyte = bool(component_set & _AMINES) or any(_has_ion(value) for value in normalized) or acid_water or aqueous_hf
        acid = bool(component_set & _ACID_GASES) and not aqueous_hf
        water_hydrocarbon = "WATER" in component_set and bool(component_set & _IMMISCIBLE_ORGANICS)
        liquid_liquid_context = water_hydrocarbon and not vapor_only and not hot_gas
        polar_light_gas = bool(component_set & _POLAR_SOLVENTS) and bool(component_set & _LIGHT_GASES)
        nonpolar = not bool(component_set & (_POLAR_SOLVENTS | _ACID_GASES | _AMINES))
        high_pressure = pressure is not None and pressure[0] >= 15.0
        cryogenic = temperature is not None and temperature[1] <= -40.0
        syngas_components = bool(component_set & {"CO", "H2", "CH4"}) and bool(component_set & _SYNGAS_PRODUCTS)
        high_pressure_syngas = syngas_components and pressure is not None and pressure[0] >= 10.0
        hot_syngas_reaction = syngas_components and (
            (hot_gas and bool(blocks) and blocks <= _REACTION_BLOCKS)
            or (vapor_only and not separation)
        )

        family = "polar-organic"
        candidates: list[dict[str, Any]] = []
        warnings: list[str] = []
        evidence_query = "NRTL UNIQUAC 二元交互参数"
        if petroleum_fraction:
            family = "petroleum-fraction"
            candidates = [
                _candidate("BK10", "炼油宽沸程烃馏分与原油切割的专用物性方法", ["Assay/BLEND 与石油假组分参数"]),
                _candidate("PENG-ROB", "石油烃馏分高压/气相段的常用立方型备选", ["PR 二元交互参数与 FREE-WATER 设置"]),
                _candidate("GRAYSON", "炼油宽沸程与高温烃体系的备选方法", ["Grayson 参数与馏分切割依据"]),
                _candidate("CHAO-SEA", "炼油烃类汽液平衡的备选方法", ["Chao-Seader 参数与适用温区"]),
            ]
            warnings.append("石油假组分/Assay/BLEND 体系应优先采用炼油物性方法，并按馏分温区、自由水与相态复核 BK10/PENG-ROB/GRAYSON/CHAO-SEA。")
            evidence_query = "BK10 PENG-ROB GRAYSON CHAO-SEA 石油 假组分 Assay BLEND"
        elif electrolyte:
            family = "electrolyte"
            if aqueous_hf:
                candidates = [
                    _candidate("ENRTL-HF", "含水 HF 体系优先使用专用电解质方法", ["HENRY-COMPS", "CHEMISTRY"]),
                    _candidate("ELECNRTL", "含水 HF 的备选电解质方法", ["HENRY-COMPS", "CHEMISTRY"]),
                    _candidate("ENRTL-RK", "含水 HF 的通用电解质对比方法", ["HENRY-COMPS", "CHEMISTRY"]),
                ]
            else:
                candidates = [
                    _candidate("ELECNRTL", "离子/醇胺体系首选电解质活度系数模型", ["HENRY-COMPS", "CHEMISTRY"]),
                    _candidate("ENRTL-RK", "胺法脱碳脱硫与酸性水汽提的常用电解质方法", ["HENRY-COMPS", "CHEMISTRY"]),
                ]
            warnings.append("电解质体系必须同时声明 HENRY-COMPS 与 CHEMISTRY，并核对真实/表观组分口径。")
            evidence_query = "ELECNRTL ENRTL-RK ENRTL-HF HENRY-COMPS CHEMISTRY"
        elif high_pressure_syngas or hot_syngas_reaction:
            family = "high-pressure-syngas"
            candidates = [
                _candidate("SRK", "高压/高温气相合成气与醇醚体系的常用 EOS", ["SRK 二元交互参数"]),
                _candidate("PSRK", "高压合成气与极性产物的 EOS-Gamma 对比方法", ["PSRK 二元交互参数"]),
                _candidate("PENG-ROB", "高压合成气与深冷/反应段的常用立方型方法", ["PR 二元交互参数"]),
                _candidate("PR-BM", "高压宽沸程合成气的对比方法", ["PR-BM 二元交互参数"]),
            ]
            warnings.append("高压或高温气相合成气段优先 EOS；若与低压闪蒸/精馏共存，应评估分段物性或 PSRK/NRTL-RK + HENRY-COMPS。")
            evidence_query = "SRK PSRK PENG-ROB PR-BM 合成气 甲醇"
        elif acid:
            family = "associating-acid"
            candidates = [
                _candidate("NRTL-HOC", "无水气相羧酸/HF 缔合需硬球校正", ["HOC", "VLE/LLE 参数"]),
                _candidate("UNIQ-HOC", "无水气相羧酸/HF 的备选缔合活度系数方法", ["HOC", "VLE/LLE 参数"]),
            ]
            warnings.append("气相二聚缔合显著，禁止裸用 NRTL/UNIQUAC；必须启用 HOC。")
            evidence_query = "NRTL-HOC UNIQ-HOC 缔合"
        elif liquid_liquid_context or (lle and "WATER" in component_set):
            family = "liquid-liquid"
            candidates = [
                _candidate("NRTL", "水/烃或芳烃液液分相首选，须使用 LLE 参数", ["LLE-ASPEN", "VLLE/DECANTER"]),
                _candidate("UNIQUAC", "液液分相的备选活度系数法", ["LLE 参数", "VLLE/DECANTER"]),
                _candidate("UNIFAC-LL", "缺少实验二元参数时的液液分相预测备选", ["LLE 验证", "VLLE/DECANTER"]),
            ]
            warnings.append("存在液液分层/非均相共沸风险：核查 VLLE/DECANTER，严禁在三相分离中继承裸立方型方程（INP014）。")
            evidence_query = "液液 NRTL UNIQUAC DECANTER VLLE"
        elif polar_light_gas:
            family = "polar-light-gas"
            candidates = [
                _candidate("NRTL-RK", "极性液相+超临界轻气推荐活度系数+EOS，并配 Henry", ["HENRY-COMPS"]),
                _candidate("PSRK", "高压极性/轻气体系的 EOS-Gamma 对比方法", ["HENRY-COMPS", "二元交互参数"]),
                _candidate("PR-BM", "高压轻气/合成气的立方型对比方法", ["PR-BM 二元交互参数"]),
            ]
            warnings.append("活度系数法含 H2/N2/CO/CH4/O2/CO2 等轻气时，必须声明 HENRY-COMPS（INP012）。")
            evidence_query = "HENRY-COMPS NRTL-RK PSRK 轻气"
        elif nonpolar or high_pressure or cryogenic or vapor_only or hot_gas:
            family = "hydrocarbon-eos"
            candidates = [
                _candidate("PENG-ROB", "高压烃类、合成气与深冷分离的常用 EOS", ["PR 二元交互参数"]),
                _candidate("SRK", "烃类/深冷体系的成熟备选 EOS", ["SRK 二元交互参数"]),
                _candidate("PSRK", "高压含轻气/极性组分的 EOS-Gamma 对比方法", ["PSRK 二元交互参数"]),
                _candidate("PR-BM", "高压合成气与宽沸程体系的对比方法", ["PR-BM 二元交互参数"]),
            ]
            if high_pressure or cryogenic:
                warnings.append("高压或深冷工况优先 EOS，并核对轻组分交互参数与自由水设置。")
            evidence_query = "PENG-ROB SRK PSRK PR-BM 深冷 高压"
        else:
            candidates = [
                _candidate("NRTL", "中低压极性有机物精馏/闪蒸首选", ["完整 VLE 二元交互参数"]),
                _candidate("NRTL-RK", "需兼顾低压活度与较高压 EOS 校正时的备选", ["完整 VLE 二元交互参数"]),
                _candidate("UNIQUAC", "极性有机物体系的备选活度系数法", ["完整 VLE 二元交互参数"]),
            ]
            warnings.append("逐对核查二元交互参数来源、温区与 LLE/VLE 数据银行，不能只选方法名。")
        if lle and family not in {"electrolyte", "associating-acid", "liquid-liquid"}:
            warnings.append("显式 LL/VLL 相态要求需确认方法支持 LLE，并配置第二液相关键组分。")
        required: list[str] = []
        for candidate in candidates:
            if candidate["method"] not in LEGAL_PROPERTY_METHODS:
                raise ValueError(f"illegal recommended property method: {candidate['method']}")
            for setting in candidate["required_settings"]:
                if setting not in required:
                    required.append(setting)
        evidence = self.search_rules(query=evidence_query, top_k=4)
        return {
            "components": normalized,
            "family": family,
            "recommended_method": candidates[0]["method"],
            "candidates": candidates,
            "required_settings": required,
            "warnings": warnings,
            "evidence": evidence,
            "conditions": {
                "temp_c_range": temperature, "pres_bar_range": pressure,
                "phases": sorted(phase_set), "block_types": sorted(blocks),
            },
        }

    def advise_spec(self, spec: Mapping[str, Any]) -> EngineeringAdvisoryDict:
        if not isinstance(spec, Mapping):
            return _incomplete_advisory("spec root must be an object")
        incomplete = _spec_incomplete_reasons(spec)
        if incomplete:
            return _incomplete_advisory("; ".join(incomplete))
        components = _spec_components(spec)
        method = str(spec.get("property_method", "")).strip().upper()
        temperature, pressure = _spec_conditions(spec)
        phases = _spec_phases(spec)
        block_types = _spec_block_types(spec)
        petroleum_fraction = "PETROFRAC" in block_types or any(
            bool(spec.get(key)) for key in ("pseudocomponents", "assays", "assay_blends")
        )
        recommendation = self._recommend_property_method(
            components, temp_c_range=temperature, pres_bar_range=pressure,
            phases=phases, block_types=block_types, petroleum_fraction=petroleum_fraction,
        )
        selected = _selected_method(method)
        warnings: list[dict[str, Any]] = []
        if _uses_barg(spec):
            _warn(warnings, "INFO", "UNIT_BARG_APPROX", "BARG 已按 1.01325 bar 大气压近似换算为绝压，正式计算前应核对现场压力基准。")
        if set(block_types) & {"SEP", "SEP2"}:
            _warn(
                warnings, "MEDIUM", "CONCEPTUAL_SEPARATOR",
                "概念分割器 SEP/SEP2 仅限初步物料衡算，严禁在正式能耗或经济交付中冒充真实精馏/萃取设备。",
            )
        if set(block_types) & {"DSTWU", "DISTL"}:
            _warn(
                warnings, "INFO", "SHORTCUT_COLUMN",
                "DSTWU/DISTL 捷径塔适用于初步筛选，并用其理论板数、回流比和进料板估计为 RADFRAC 严格计算提供初值。",
            )
        if "RYIELD" in block_types:
            _warn(
                warnings, "MEDIUM", "CONCEPTUAL_REACTOR",
                "RYIELD 不自动校验原子平衡；产率分布必须有实验或文献关联依据，并在交付前单独核对元素闭合。",
            )
        if "PETROFRAC" in block_types:
            _warn(
                warnings, "INFO", "PETROFRAC_PETROLEUM",
                "PETROFRAC 炼油主分馏应核对原油 Assay/BLEND、炉进料方式、中段回流与侧线汽提；"
                "含水汽提需设置 FREE-WATER，并按体系选择 BK10、PENG-ROB、GRAYSON 或 CHAO-SEA。",
            )
        if "MULTIFRAC" in block_types:
            _warn(
                warnings, "INFO", "MULTIFRAC_COUPLED_COLUMNS",
                "MULTIFRAC 子塔必须通过 CONNECT-STRE 连通，并核对各塔板数、压力、相态和虚拟流股；"
                "V15 使用 12 字符原生关键字 PSEUDO-STREA 与 CONNECT-STRE。",
            )
        component_set = set(components)
        electrolyte = recommendation["family"] == "electrolyte"
        acid = recommendation["family"] == "associating-acid"
        water_hydrocarbon = "WATER" in component_set and bool(component_set & _IMMISCIBLE_ORGANICS)
        polar_light_gas = bool(component_set & _POLAR_SOLVENTS) and bool(component_set & _LIGHT_GASES)
        phase_set = {phase.strip().upper().replace("-", "") for phase in phases}
        vapor_only = bool(phase_set) and phase_set <= {"V", "VAPOR"}
        separation = bool(set(block_types) & _SEPARATION_BLOCKS)
        hot_gas = temperature is not None and temperature[0] >= 180.0 and not separation
        low_pressure_polar = (
            pressure is not None and pressure[1] < 15.0
            and recommendation["family"] not in {"high-pressure-syngas", "hydrocarbon-eos", "liquid-liquid"}
            and not vapor_only and not hot_gas
            and bool(component_set & _POLAR_SOLVENTS) and not acid and not electrolyte
        )
        if electrolyte and selected not in _ELECTROLYTE_METHODS:
            _warn(warnings, "HIGH", "PROPERTY_ELECTROLYTE", "离子/醇胺/酸水体系未选择 ELECNRTL/ENRTL-RK/ENRTL-HF 电解质方法。")
        if acid and "HOC" not in method:
            _warn(warnings, "HIGH", "PROPERTY_HOC", "无水气相羧酸/HF 体系未启用 -HOC，气相缔合会导致 VLE 偏差。")
        if water_hydrocarbon and selected in _CUBIC_METHODS:
            lle_blocks = [
                block for block in spec.get("blocks", [])
                if isinstance(block, dict) and str(block.get("type", "")).strip().upper() in {"FLASH3", "DECANTER", "RADFRAC"}
            ]
            overridden = all(
                isinstance(block.get("property_method"), str)
                and block["property_method"].strip().upper() in _BLOCK_ACTIVITY_METHODS
                for block in lle_blocks
            )
            if vapor_only or hot_gas:
                _warn(warnings, "INFO", "INP014", "当前为高温/气相水-烃段；若下游冷凝出现液液分层，应改用 NRTL/UNIQUAC 并核查 VLLE/DECANTER。")
            elif not (lle_blocks and overridden):
                _warn(warnings, "HIGH", "INP014", "含水烃/芳烃液相或分离体系使用裸立方型方程，存在液液分相误判风险。")
        if low_pressure_polar and selected in _CUBIC_METHODS:
            _warn(warnings, "HIGH", "PROPERTY_POLAR_EOS", "已确认中低压极性水醇/有机物体系误用 PENG-ROB/SRK/PR-BM。")
        if polar_light_gas and selected in _ACTIVITY_METHODS and not _structured_setting(spec, "HENRY-COMPS"):
            _warn(warnings, "HIGH", "INP012", "活度系数法含超临界轻气，但结构化规格未声明 HENRY-COMPS。")
        if electrolyte:
            for setting in ("HENRY-COMPS", "CHEMISTRY"):
                if not _structured_setting(spec, setting):
                    _warn(warnings, "HIGH", "PROPERTY_ELECTROLYTE_REQUIRED", f"电解质规格缺少结构化必配项 {setting}。")
        if recommendation["family"] == "high-pressure-syngas" and separation:
            _warn(warnings, "INFO", "SYNGAS_SEGMENTED_PROPERTIES", "高压/高温合成气与低压分离段共存，建议评估分段物性或 PSRK/NRTL-RK + HENRY-COMPS。")
        candidate_methods = {candidate["method"] for candidate in recommendation["candidates"]}
        compatible = selected in candidate_methods or (
            electrolyte and selected in _ELECTROLYTE_METHODS
        ) or (acid and "HOC" in method)
        if not compatible:
            _warn(warnings, "MEDIUM", "PROPERTY_RECOMMENDATION", f"当前 {selected or '<missing>'} 与推荐 {recommendation['recommended_method']} 不一致，需双方法复算并记录依据。")
        block_pitfalls = self._block_pitfalls(spec)
        topology_checks = self._topology_checks(spec, components, warnings)
        matched_rules = self.search_rules(query=" ".join([*components, method, *block_types]), top_k=8)
        reference_cases = self.search_cases(components=components, blocks=block_types, top_k=5)
        return {
            "warnings": warnings,
            "property_check": {
                "selected_method": method,
                "recommended_method": recommendation["recommended_method"],
                "family": recommendation["family"],
                "compatible": compatible,
                "required_settings": recommendation["required_settings"],
                "candidates": recommendation["candidates"],
                "conditions": recommendation["conditions"],
            },
            "block_pitfalls": block_pitfalls,
            "topology_checks": topology_checks,
            "matched_rules": matched_rules,
            "reference_cases": reference_cases,
        }

    def _block_pitfalls(self, spec: Mapping[str, Any]) -> list[dict[str, Any]]:
        tips = {
            "RADFRAC": ["逐板压降与进料/产品相态必须有依据；三相塔用 STANDARD 并核 VLLE。", "操作规格、初值与回流量级需与进料总流量一致。"],
            "PETROFRAC": ["核对 Assay/BLEND、加热炉进料约定、过汽化率、中段回流与侧线汽提。", "自由水采出需 FREE-WATER，并按原油馏分范围复核 BK10/PENG-ROB/GRAYSON/CHAO-SEA。"],
            "MULTIFRAC": ["所有子塔须由 CONNECT-STRE 构成连通图，板号必须落在对应 COLSP-NSTAGE 内。", "使用 V15 原生 PSEUDO-STREA/CONNECT-STRE，并核对虚拟流股与外部流股命名。"],
            "HEATX": ["使用原生 corrected LMTD/zone 最小温差，不能用端点温差代替 pinch。", "显式给出冷热侧压降与公用工程/热负荷边界。"],
            "RPLUG": ["本机 V15 契约要求 NTUBE>=2，并核对反应相态、催化剂量与压降。", "动力学参数单位、浓度基准和反应集绑定必须完整。"],
            "RCSTR": ["核查 NPHASE、PHASE、反应集与体积；两相必须给相体积分率。", "CAT 质量基准动力学不能直接用于 RCSTR。"],
            "RSTOIC": ["循环内 CONVERSION 按总进料计算，需评估 EXTENT 与惰性累积。", "化学计量系数必须有反应物和生成物。"],
            "FLASH2": ["核对压力、温度/热负荷/汽相分率组合与自由水/LLE 设置。", "闪蒸不收敛时先查进料相态与物性方法。"],
            "FSPLIT": ["分流分率之和不得超过 1，N 股出口只需规定 N-1 股。", "不要用隐藏 Calculator 强行制造产品。"],
            "MIXER": ["混合器不提供反应或分离自由度，需核对背压与各股进料相态。"],
        }
        results: list[dict[str, Any]] = []
        blocks = spec.get("blocks", [])
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type", "")).strip().upper()
            if not block_type:
                continue
            results.append({
                "block_id": str(block.get("id", "")),
                "block_type": block_type,
                "tips": tips.get(block_type, ["核对该模块的原生参数、压降、相态与结果路径。"]),
                "matched_rules": self.search_rules(block_type=block_type, top_k=2),
            })
        return results

    def _topology_checks(
        self, spec: Mapping[str, Any], components: list[str], warnings: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        checks: list[dict[str, Any]] = []
        has_recycle = any(key in spec for key in ("recycle", "recycles", "tear", "tears"))
        streams = spec.get("streams", []) if isinstance(spec.get("streams"), list) else []
        roles = _safe_stream_roles(spec)
        feed_components: set[str] = set()
        product_ids: set[str] = set()
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            stream_id = str(stream.get("id", "")).strip().upper()
            role = roles.get(stream_id, str(stream.get("role", "")).strip().upper())
            composition = stream.get("composition", {})
            if role == "FEED" and isinstance(composition, dict):
                feed_components.update(canonical_components(list(composition)))
            if role == "PRODUCT":
                product_ids.add(stream_id)
        blocks = spec.get("blocks", []) if isinstance(spec.get("blocks"), list) else []
        block_types = {
            str(block.get("id", "")).strip().upper(): str(block.get("type", "")).strip().upper()
            for block in blocks if isinstance(block, dict)
        }
        connections = spec.get("connections", []) if isinstance(spec.get("connections"), list) else []
        outlets: list[tuple[str, str, str]] = []
        for connection in connections:
            if not isinstance(connection, dict):
                continue
            source = str(connection.get("from", "")).strip().upper()
            target = str(connection.get("to", "")).strip().upper()
            target_id = target.partition(":")[0]
            if target_id not in product_ids:
                continue
            source_id, separator, port = source.partition(":")
            outlets.append((target_id, block_types.get(source_id, ""), port if separator else ""))
        named_vent = any(re.search(r"PURGE|VENT|BLEED|RELEASE", identifier) for identifier in product_ids)
        gas_vent = any(port in _GAS_PORTS for _, _, port in outlets)
        split_vent = any(
            block_type == "FSPLIT" and _block_in_cycle(source_id, block_types, connections)
            for source_id, block_type, _ in outlets
        )
        all_liquid = bool(outlets) and all(port in _LIQUID_PORTS for _, _, port in outlets)
        consumed_components = _consumed_components(spec)
        inert = sorted((feed_components & (_INERT_GASES | _LIGHT_GASES)) - consumed_components)
        if has_recycle and inert and all_liquid and not (named_vent or gas_vent or split_vent):
            message = f"循环进料含未消耗惰性/轻组分 {', '.join(inert)}，所有产品出口均为液相且未见气相排空/分流，存在累积隐患。"
            checks.append({"status": "WARNING", "code": "INERT_ACCUMULATION", "message": message, "components": inert})
            _warn(warnings, "HIGH", "INERT_ACCUMULATION", message)
        else:
            checks.append({"status": "OK", "code": "RECYCLE_INERT", "message": "未发现明确的惰性组分无液相排空累积风险。"})
        return checks


def _safe_stream_roles(spec: Mapping[str, Any]) -> dict[str, str]:
    try:
        from flowsheet_spec import stream_roles

        return stream_roles(spec)
    except Exception:
        streams = spec.get("streams") if isinstance(spec.get("streams"), list) else []
        blocks = spec.get("blocks") if isinstance(spec.get("blocks"), list) else []
        stream_ids = {str(item.get("id", "")).strip().upper() for item in streams if isinstance(item, dict)}
        block_ids = {str(item.get("id", "")).strip().upper() for item in blocks if isinstance(item, dict)}
        produced: set[str] = set()
        consumed: set[str] = set()
        connections = spec.get("connections") if isinstance(spec.get("connections"), list) else []
        for connection in connections:
            if not isinstance(connection, dict):
                continue
            source = str(connection.get("from", "")).strip().upper().partition(":")[0]
            target = str(connection.get("to", "")).strip().upper().partition(":")[0]
            if source in block_ids and target in stream_ids:
                produced.add(target)
            if target in block_ids and source in stream_ids:
                consumed.add(source)
        roles: dict[str, str] = {}
        for item in streams:
            if not isinstance(item, dict):
                continue
            stream_id = str(item.get("id", "")).strip().upper()
            explicit = str(item.get("role", "")).strip().upper()
            if explicit == "TEAR" or stream_id in produced and stream_id in consumed:
                roles[stream_id] = "TEAR" if explicit == "TEAR" else "INTERMEDIATE"
            elif stream_id in produced:
                roles[stream_id] = "PRODUCT"
            elif stream_id in consumed:
                roles[stream_id] = "FEED"
            else:
                roles[stream_id] = explicit or "UNCONNECTED"
        return roles


def _block_in_cycle(block_id: str, block_types: Mapping[str, str], connections: list[Any]) -> bool:
    if not block_id:
        return False
    graph: dict[str, set[str]] = defaultdict(set)
    for connection in connections:
        if not isinstance(connection, dict):
            continue
        source = str(connection.get("from", "")).strip().upper().partition(":")[0]
        target = str(connection.get("to", "")).strip().upper().partition(":")[0]
        if source and target:
            graph[source].add(target)
    queue = list(graph.get(block_id, set()))
    seen: set[str] = set()
    while queue:
        node = queue.pop()
        if node == block_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        queue.extend(graph.get(node, set()))
    return False


def _spec_incomplete_reasons(spec: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    components = spec.get("components")
    if not isinstance(components, list) or not components:
        reasons.append("components must be a non-empty list")
    elif not _spec_components(spec):
        reasons.append("components must contain valid component declarations")
    if not isinstance(spec.get("blocks"), list):
        reasons.append("blocks must be a list")
    elif any(not isinstance(item, dict) for item in spec["blocks"]):
        reasons.append("blocks entries must be objects")
    if not isinstance(spec.get("streams"), list):
        reasons.append("streams must be a list")
    elif any(not isinstance(item, dict) for item in spec["streams"]):
        reasons.append("streams entries must be objects")
    if "connections" in spec and not isinstance(spec.get("connections"), list):
        reasons.append("connections must be a list")
    if not isinstance(spec.get("property_method"), str) or not spec.get("property_method", "").strip():
        reasons.append("property_method must be a non-empty string")
    return reasons


def _incomplete_advisory(message: str) -> EngineeringAdvisoryDict:
    warning = {"severity": "HIGH", "code": "SPEC_INCOMPLETE", "message": message, "evidence": []}
    return {
        "warnings": [warning],
        "property_check": {
            "selected_method": "", "recommended_method": "", "family": "incomplete",
            "compatible": False, "required_settings": [], "candidates": [], "conditions": {},
        },
        "block_pitfalls": [],
        "topology_checks": [],
        "matched_rules": [],
        "reference_cases": [],
    }


def _uses_barg(spec: Mapping[str, Any]) -> bool:
    def visit(value: Any) -> bool:
        if isinstance(value, dict):
            if str(value.get("unit", "")).strip().upper() == "BARG":
                return True
            return any(visit(item) for item in value.values())
        if isinstance(value, list):
            return any(visit(item) for item in value)
        return False

    return visit(spec.get("streams", [])) or visit(spec.get("blocks", []))


def _structured_setting(spec: Mapping[str, Any], setting: str) -> bool:
    target = setting.upper().replace("_", "-")
    if target == "HENRY-COMPS" and spec.get("henry_components"):
        return True
    if target == "CHEMISTRY" and spec.get("chemistry"):
        return True

    def contains(value: Any) -> bool:
        if isinstance(value, str):
            normalized = value.upper().replace("_", "-")
            return target in normalized or target.replace("-", "") in normalized.replace("-", "")
        if isinstance(value, dict):
            return any(contains(key) or contains(item) for key, item in value.items())
        if isinstance(value, list):
            return any(contains(item) for item in value)
        return False

    return any(contains(spec.get(key)) for key in ("property_method", "property_options", "property_settings"))


def _candidate(method: str, rationale: str, required: list[str]) -> dict[str, Any]:
    return {"method": method, "rationale": rationale, "required_settings": required, "warnings": []}


def _validated_range(value: tuple[float, float] | None, label: str) -> tuple[float, float] | None:
    if value is None:
        return None
    if len(value) != 2 or any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item) for item in value):
        raise ValueError(f"{label} must contain two finite numbers")
    lower, upper = float(value[0]), float(value[1])
    if lower > upper:
        raise ValueError(f"{label} lower bound must not exceed upper bound")
    return lower, upper


_CATION_RE = re.compile(r"[A-Z][A-Z0-9]*(?:\++|\+[1-4]|[2-4]\+)", re.IGNORECASE)
_ANION_RE = re.compile(r"[A-Z][A-Z0-9]*(?:-+|[2-4]-)", re.IGNORECASE)
_MULTIVALENT_INORGANIC_ANION_RE = re.compile(
    r"(?:SO[34]|CO3|PO4|HPO4|HS2O3|S2O3|CRO4|CR2O7|C2O4|SIO3|MNO4|B4O7|S|O|SE|TE)-[2-4]",
    re.IGNORECASE,
)


def _has_ion(value: str) -> bool:
    text = value.strip()
    return any(pattern.fullmatch(text) is not None for pattern in (
        _CATION_RE, _ANION_RE, _MULTIVALENT_INORGANIC_ANION_RE,
    ))


def _selected_method(method: str) -> str:
    first = method.split("+", 1)[0].strip()
    aliases = {"PR": "PENG-ROB", "PENG-ROBINSON": "PENG-ROB"}
    return aliases.get(first, first)


def _warn(warnings: list[dict[str, Any]], severity: str, code: str, message: str) -> None:
    warnings.append({"severity": severity, "code": code, "message": message, "evidence": []})


def _spec_components(spec: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    components = spec.get("components", [])
    for component in components if isinstance(components, list) else []:
        if isinstance(component, str):
            values.append(component)
        elif isinstance(component, dict):
            values.extend(str(component[key]) for key in ("id", "name") if isinstance(component.get(key), str))
    return canonical_components(values)


def _measurement(value: Any, kind: str) -> float | None:
    if isinstance(value, dict):
        number, unit = value.get("value"), str(value.get("unit", "")).strip().upper()
    else:
        number, unit = value, ""
    if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
        return None
    number = float(number)
    if kind == "temperature":
        if unit in {"C", "°C", "CELSIUS", "DEGC"}:
            return number
        if unit in {"F", "°F", "FAHRENHEIT", "DEGF"}:
            return (number - 32) * 5 / 9
        if unit in {"R", "RANKINE"}:
            return number * 5 / 9 - 273.15
        if unit in {"K", "KELVIN", ""}:
            return number - 273.15
    else:
        if unit == "BARG":
            return number + 1.01325
        factors = {
            "BAR": 1.0, "KPA": 0.01, "PA": 0.00001, "MPA": 10.0,
            "ATM": 1.01325, "PSI": 0.0689475729, "PSIA": 0.0689475729,
            "TORR": 0.001333223684, "MMHG": 0.001333223684, "": 1.0,
        }
        if unit in factors:
            return number * factors[unit]
    return None


def _spec_conditions(spec: Mapping[str, Any]) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    temperatures: list[float] = []
    pressures: list[float] = []
    streams = spec.get("streams", []) if isinstance(spec.get("streams"), list) else []
    blocks = spec.get("blocks", []) if isinstance(spec.get("blocks"), list) else []
    for record in streams:
        if isinstance(record, dict):
            for key, target in (("temperature", temperatures), ("pressure", pressures)):
                value = _measurement(record.get(key), "temperature" if key == "temperature" else "pressure")
                if value is not None:
                    target.append(value)
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("parameters"), dict):
            continue
        parameters = block["parameters"]
        for key, target in (("TEMP", temperatures), ("PRES", pressures)):
            value = _measurement(parameters.get(key), "temperature" if key == "TEMP" else "pressure")
            if value is not None:
                target.append(value)
    temperature = (min(temperatures), max(temperatures)) if temperatures else None
    pressure = (min(pressures), max(pressures)) if pressures else None
    return temperature, pressure


def _spec_phases(spec: Mapping[str, Any]) -> list[str]:
    phases: list[str] = []
    for key in ("phases", "valid_phases"):
        value = spec.get(key)
        if isinstance(value, str):
            phases.append(value)
        elif isinstance(value, list):
            phases.extend(str(item) for item in value)
    assumptions = spec.get("assumptions", [])
    if isinstance(assumptions, list):
        for item in assumptions:
            if isinstance(item, str) and re.search(r"\b(?:VLL|LLE|V-L-L|L-L)\b", item, re.IGNORECASE):
                phases.append(item)
    return phases


def _spec_block_types(spec: Mapping[str, Any]) -> list[str]:
    blocks = spec.get("blocks", [])
    return sorted({str(block.get("type", "")).strip().upper() for block in blocks if isinstance(block, dict)} - {""})


def _consumed_components(spec: Mapping[str, Any]) -> set[str]:
    consumed: set[str] = set()
    blocks = spec.get("blocks", []) if isinstance(spec.get("blocks"), list) else []
    bound_reaction_ids: set[str] = set()
    for block in blocks:
        if not isinstance(block, dict) or str(block.get("type", "")).strip().upper() not in {"RPLUG", "RCSTR"}:
            continue
        parameters = block.get("parameters", {})
        if isinstance(parameters, dict) and isinstance(parameters.get("REACTION_SET"), str):
            bound_reaction_ids.add(parameters["REACTION_SET"].strip().upper())
    reactions = spec.get("reactions", []) if isinstance(spec.get("reactions"), list) else []
    for reaction_set in reactions:
        if not isinstance(reaction_set, dict) or str(reaction_set.get("id", "")).strip().upper() not in bound_reaction_ids:
            continue
        for reaction in reaction_set.get("reactions", []) if isinstance(reaction_set.get("reactions"), list) else []:
            if not isinstance(reaction, dict) or not isinstance(reaction.get("stoichiometry"), dict):
                continue
            consumed.update(canonical_components([
                component for component, coefficient in reaction["stoichiometry"].items()
                if isinstance(coefficient, (int, float)) and not isinstance(coefficient, bool) and coefficient < 0
            ]))
    for block in blocks:
        if not isinstance(block, dict) or str(block.get("type", "")).strip().upper() != "RSTOIC":
            continue
        parameters = block.get("parameters", {})
        if not isinstance(parameters, dict) or not isinstance(parameters.get("STOIC"), list):
            continue
        conversions = parameters.get("CONV", []) if isinstance(parameters.get("CONV"), list) else []
        for index, reaction in enumerate(parameters["STOIC"]):
            conversion = conversions[index] if index < len(conversions) else None
            fraction = conversion.get("fraction") if isinstance(conversion, dict) else None
            if isinstance(fraction, bool) or not isinstance(fraction, (int, float)) or fraction <= 0:
                continue
            if isinstance(reaction, dict):
                consumed.update(canonical_components([
                    component for component, coefficient in reaction.items()
                    if isinstance(coefficient, (int, float)) and not isinstance(coefficient, bool) and coefficient < 0
                ]))
    return consumed


_ENGINE: ChemKB | None = None


def get_engine() -> ChemKB:
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = ChemKB()
    return _ENGINE


def recommend_property_method(
    components: Sequence[str], *, temp_c_range: tuple[float, float] | None = None,
    pres_bar_range: tuple[float, float] | None = None, phases: Sequence[str] | None = None,
    petroleum_fraction: bool = False,
) -> PropertyRecommendationDict:
    return get_engine().recommend_property_method(
        components, temp_c_range=temp_c_range, pres_bar_range=pres_bar_range, phases=phases,
        petroleum_fraction=petroleum_fraction,
    )


def search_cases(
    *, components: Sequence[str] = (), blocks: Sequence[str] = (), query: str = "", top_k: int = 5,
) -> list[CaseMatchDict]:
    return get_engine().search_cases(components=components, blocks=blocks, query=query, top_k=top_k)


def search_rules(
    *, query: str = "", block_type: str | None = None, topic: str | None = None, top_k: int = 8,
) -> list[RuleMatchDict]:
    return get_engine().search_rules(query=query, block_type=block_type, topic=topic, top_k=top_k)


def advise_spec(spec: Mapping[str, Any]) -> EngineeringAdvisoryDict:
    return get_engine().advise_spec(spec)


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _range_argument(value: str, label: str) -> tuple[float, float]:
    try:
        numbers = [float(item.strip()) for item in value.split(",")]
        if len(numbers) != 2:
            raise ValueError
        result = _validated_range((numbers[0], numbers[1]), label)
        assert result is not None
        return result
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{label} must be LOW,HIGH") from exc


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    recommend = commands.add_parser("recommend-props", help="recommend Aspen property methods")
    recommend.add_argument("--components", required=True, help="comma-separated component names or aliases")
    recommend.add_argument("--temp-c", type=lambda value: _range_argument(value, "--temp-c"))
    recommend.add_argument("--pres-bar", type=lambda value: _range_argument(value, "--pres-bar"))
    recommend.add_argument("--phases", help="comma-separated phases, for example VLL")
    recommend.add_argument("--json", action="store_true")
    rules = commands.add_parser("search-rules", help="search master rules and reference sections")
    rules.add_argument("--query", default="")
    rules.add_argument("--block")
    rules.add_argument("--topic")
    rules.add_argument("--top-k", type=int, default=8)
    rules.add_argument("--json", action="store_true")
    cases = commands.add_parser("search-cases", help="search reviewed and built-in examples")
    cases.add_argument("--components", default="")
    cases.add_argument("--blocks", default="")
    cases.add_argument("--query", default="")
    cases.add_argument("--top-k", type=int, default=5)
    cases.add_argument("--json", action="store_true")
    advise = commands.add_parser("advise", help="run a non-destructive engineering preflight")
    advise.add_argument("spec", type=Path)
    advise.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "recommend-props":
            result = recommend_property_method(
                _csv(args.components), temp_c_range=args.temp_c, pres_bar_range=args.pres_bar,
                phases=_csv(args.phases) if args.phases else None,
            )
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                print(f"FAMILY {result['family']}")
                print(f"RECOMMENDED {result['recommended_method']}")
                for candidate in result["candidates"]:
                    print(f"- {candidate['method']}: {candidate['rationale']}")
                for warning in result["warnings"]:
                    print(f"WARNING: {warning}")
            return 0
        if args.command == "search-rules":
            result = search_rules(query=args.query, block_type=args.block, topic=args.topic, top_k=args.top_k)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                for match in result:
                    print(f"[{match['kind']}] {match['rule_id']} {match['title']} score={match['score']}")
                    print(f"  {match['source_path']}")
                    print(f"  {match['text'][:240]}")
            return 0
        if args.command == "search-cases":
            result = search_cases(components=_csv(args.components), blocks=_csv(args.blocks), query=args.query, top_k=args.top_k)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            else:
                for match in result:
                    print(f"[{match['kind']}] {match['id']} score={match['score']}")
                    print(f"  {match['relative_path']}")
                    print(f"  components={','.join(match['components'])}")
                    if match["do_not_copy"]:
                        print(f"  do_not_copy={'; '.join(match['do_not_copy'])}")
            return 0
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
        if not isinstance(spec, dict):
            raise ValueError("spec root must be an object")
        result = advise_spec(spec)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            counts = Counter(item["severity"] for item in result["warnings"])
            print(f"ADVISORY warnings={len(result['warnings'])} HIGH={counts['HIGH']} MEDIUM={counts['MEDIUM']} INFO={counts['INFO']}")
            print(f"PROPERTY selected={result['property_check']['selected_method']} recommended={result['property_check']['recommended_method']} compatible={result['property_check']['compatible']}")
            for warning in result["warnings"]:
                print(f"{warning['severity']} {warning['code']}: {warning['message']}")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
