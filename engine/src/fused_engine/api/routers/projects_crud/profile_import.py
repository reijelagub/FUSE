"""Project setup profile import: loads macros, blocking rules, comparisons, libraries, and semantic types."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, status
from pydantic import ValidationError

from fused_engine.api.deps import get_current_store, prob, require_col, verify_token
from fused_engine.api.routers.blocking import validate_rules_or_400
from fused_engine.api.routers.comparisons import _validate_and_normalize_comparisons
from fused_engine.api.routers.normalize import _validate_macro
from fused_engine.blocking import validate_blocking_sql
from fused_engine.cache import invalidate_cache_sync
from fused_engine.ingest import validate_local_file_path
from fused_engine.libraries import SynonymStore
from fused_engine.schemas import (
    BlockingRule,
    ComparisonConfig,
    ComparisonLevel,
    MacroDefinition,
    ProjectProfileImportRequest,
    ProjectProfileImportResponse,
)
from fused_engine.storage.store import ProjectStore

router = APIRouter(tags=["Projects"], dependencies=[Depends(verify_token)])

_MAX_PROFILE_BYTES = 10_485_760
_COMPARISON_LEVEL_FIELDS = frozenset(ComparisonLevel.model_fields)


class _ParsedProfile:
    __slots__ = ("blocking", "comparisons", "deterministic_rules", "libraries", "macros", "semantic_types")

    def __init__(self) -> None:
        self.macros: list[MacroDefinition] | None = None
        self.blocking: list[BlockingRule] | None = None
        self.comparisons: list[ComparisonConfig] | None = None
        self.libraries: list[dict[str, Any]] | None = None
        self.semantic_types: dict[str, str] | None = None
        self.deterministic_rules: list[str] | None = None


def _load_profile_payload(req: ProjectProfileImportRequest) -> dict[str, Any]:
    if req.profile is not None:
        return dict(req.profile)
    if not req.file_path or not req.file_path.strip():
        raise prob(
            status.HTTP_400_BAD_REQUEST,
            "MISSING_PROFILE_SOURCE",
            "Provide either an inline 'profile' JSON object or a local 'file_path'.",
            "Select a FUSE profile or model-package .json file, or paste valid profile JSON.",
        )
    path = validate_local_file_path(req.file_path, label="Profile JSON file")
    if path.suffix.lower() != ".json":
        raise prob(
            status.HTTP_400_BAD_REQUEST,
            "UNSUPPORTED_FORMAT",
            f"Unsupported profile file format '{path.suffix}'. Expected '.json'.",
            "Select a .json file exported from FUSE (model package or setup profile).",
        )
    if path.stat().st_size > _MAX_PROFILE_BYTES:
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "PROFILE_TOO_LARGE",
            "Profile file exceeds the 10 MB limit.",
            "Import a smaller JSON profile containing only setup configuration.",
        )
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_JSON",
            f"Could not parse profile JSON: {exc}",
            "Verify the file is valid UTF-8 JSON.",
        ) from exc
    if not isinstance(parsed, dict):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_JSON",
            "Profile JSON root must be an object.",
            "Provide a FUSE project config or model-package JSON object.",
        )
    return parsed


def _parse_macros(raw: object, syn_store: SynonymStore) -> list[MacroDefinition]:
    if not isinstance(raw, list):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_MACROS",
            "Profile 'macros' section must be a list.",
            "Ensure 'macros' (or 'macros_config') is a JSON array of macro definitions.",
        )
    out: list[MacroDefinition] = []
    for idx, item in enumerate(raw):
        try:
            macro = MacroDefinition.model_validate(item)
        except ValidationError as exc:
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_MACROS",
                f"Invalid macro at index {idx}: {exc.errors()[0]['msg']}",
                "Verify each macro has id, name, input_column, output_column, and valid steps.",
            ) from exc
        _validate_macro(macro, syn_store)
        out.append(macro)
    return out


def _coerce_blocking_rule(item: object, idx: int) -> BlockingRule:
    default_id = f"imported_br_{idx + 1}"
    if isinstance(item, str):
        return BlockingRule(id=default_id, rule_sql=item.strip())
    if isinstance(item, Mapping):
        rule_sql = str(item.get("rule_sql") or item.get("blocking_rule") or "").strip()
        arrays = item.get("arrays_to_explode")
        return BlockingRule(
            id=str(item.get("id") or default_id),
            rule_sql=rule_sql,
            description=str(item.get("description") or ""),
            enabled=bool(item.get("enabled", True)),
            arrays_to_explode=[str(a) for a in arrays] if isinstance(arrays, list) else None,
        )
    raise ValueError(f"Unsupported blocking rule entry at index {idx}")


def _parse_blocking(raw: object) -> list[BlockingRule]:
    if not isinstance(raw, list):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_BLOCKING",
            "Profile 'blocking' section must be a list.",
            "Ensure 'blocking' (or 'splink_settings.blocking_rules_to_generate_predictions') is a JSON array.",
        )
    coerced: list[BlockingRule] = []
    for idx, item in enumerate(raw):
        try:
            coerced.append(_coerce_blocking_rule(item, idx))
        except (ValueError, ValidationError) as exc:
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_BLOCKING",
                f"Invalid blocking rule at index {idx}: {exc}",
                "Provide valid blocking rule objects or SQL strings.",
            ) from exc
    return validate_rules_or_400(coerced)


def _coerce_comparison_level(raw_lvl: object) -> dict[str, Any]:
    if not isinstance(raw_lvl, Mapping):
        raise ValueError("Comparison level must be an object")
    lvl = {k: v for k, v in raw_lvl.items() if k in _COMPARISON_LEVEL_FIELDS}
    if not lvl.get("label") and lvl.get("label_for_charts"):
        lvl["label"] = str(lvl["label_for_charts"])
    if "tf_adjustment" not in lvl and lvl.get("tf_adjustment_column"):
        lvl["tf_adjustment"] = True
    for prob_key in ("m_probability", "u_probability"):
        val = lvl.get(prob_key)
        if isinstance(val, (int, float)) and not (0.0 < float(val) < 1.0):
            lvl.pop(prob_key, None)
    return lvl


def _parse_comparisons(raw: object) -> list[ComparisonConfig]:
    if not isinstance(raw, list):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_COMPARISONS",
            "Profile 'comparisons' section must be a list.",
            "Ensure 'comparisons' (or 'splink_settings.comparisons') is a JSON array.",
        )
    configs: list[ComparisonConfig] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_COMPARISONS",
                f"Comparison at index {idx} must be a JSON object.",
                "Provide valid Splink or FUSE comparison definitions.",
            )
        try:
            levels = [_coerce_comparison_level(lv) for lv in (item.get("comparison_levels") or ())]
            cfg = ComparisonConfig.model_validate(
                {
                    "output_column_name": str(item.get("output_column_name") or "").strip(),
                    "comparison_description": str(item.get("comparison_description") or ""),
                    "comparison_levels": levels,
                }
            )
        except (ValueError, ValidationError) as exc:
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_COMPARISONS",
                f"Invalid comparison at index {idx}: {exc}",
                "Verify output_column_name and comparison_levels syntax.",
            ) from exc
        configs.append(cfg)
    return _validate_and_normalize_comparisons(configs)


def _parse_libraries(raw: object) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_LIBRARIES",
            "Profile 'libraries' section must be a list.",
            "Ensure 'libraries' (or 'libraries_snapshot') is a JSON array of synonym entries.",
        )
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_LIBRARIES",
                f"Library entry at index {idx} must be an object.",
                "Provide entries with category, term, canonical, and optional variants.",
            )
        cat = str(item.get("category") or "").strip()
        term = str(item.get("term") or "").strip()
        canonical = str(item.get("canonical") or "").strip()
        if not cat or not term or not canonical:
            raise prob(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "INVALID_PROFILE_LIBRARIES",
                f"Library entry at index {idx} requires non-empty category, term, and canonical.",
                "Fix the incomplete synonym entry and retry.",
            )
        raw_vars = item.get("variants")
        variants = [str(v).strip() for v in raw_vars if str(v).strip()] if isinstance(raw_vars, list) else []
        out.append({"category": cat, "term": term, "canonical": canonical, "variants": variants})
    return out


def _parse_semantic_types(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_SEMANTIC_TYPES",
            "Profile 'semantic_types' must be an object mapping column names to types.",
            'Provide a JSON object such as {"company_name": "company_name"}.',
        )
    out: dict[str, str] = {}
    for col, stype in raw.items():
        col_s, st_s = str(col).strip(), str(stype).strip()
        if not col_s or not st_s:
            continue
        leaf = col_s.rpartition(".")[2]
        require_col(leaf, "column")
        out[col_s] = st_s
    return out


def _parse_deterministic_rules(raw: object) -> list[str]:
    if not isinstance(raw, list):
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "INVALID_PROFILE_BLOCKING",
            "Profile 'deterministic_matching_rules' must be a list of SQL rules.",
            "Provide a JSON array of valid blocking SQL strings.",
        )
    out: list[str] = []
    for idx, rule in enumerate(raw):
        sql = str(rule).strip()
        if not sql:
            continue
        try:
            out.append(validate_blocking_sql(sql))
        except ValueError as exc:
            raise prob(
                status.HTTP_400_BAD_REQUEST,
                "INVALID_BLOCKING_RULE",
                f"Invalid deterministic rule at index {idx}: {exc}",
                "Ensure each deterministic rule has an equi-join anchor (l.col = r.col).",
            ) from exc
    return out


def _pick_first(mapping: Mapping[str, Any], *keys: str) -> object:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _extract_profile_sections(
    payload: Mapping[str, Any], req: ProjectProfileImportRequest, syn_store: SynonymStore
) -> _ParsedProfile:
    splink_raw = payload.get("splink_settings")
    splink_cfg = splink_raw if isinstance(splink_raw, Mapping) else {}
    parsed = _ParsedProfile()
    raw_lib = _pick_first(payload, "libraries", "libraries_snapshot") if req.import_libraries else None
    if raw_lib is not None:
        parsed.libraries = _parse_libraries(raw_lib)
    raw_macros = _pick_first(payload, "macros", "macros_config") if req.import_macros else None
    if raw_macros is not None:
        parsed.macros = _parse_macros(raw_macros, syn_store)
    if req.import_blocking:
        raw_blk = (
            payload["blocking"] if "blocking" in payload else splink_cfg.get("blocking_rules_to_generate_predictions")
        )
        if raw_blk is not None:
            parsed.blocking = _parse_blocking(raw_blk)
        if payload.get("deterministic_matching_rules") is not None:
            parsed.deterministic_rules = _parse_deterministic_rules(payload["deterministic_matching_rules"])
    raw_cmp = (
        (payload["comparisons"] if "comparisons" in payload else splink_cfg.get("comparisons"))
        if req.import_comparisons
        else None
    )
    if raw_cmp is not None:
        parsed.comparisons = _parse_comparisons(raw_cmp)
    if req.import_semantic_types and payload.get("semantic_types") is not None:
        parsed.semantic_types = _parse_semantic_types(payload["semantic_types"])
    return parsed


def _collect_source_columns(cfg: Mapping[str, Any]) -> set[str]:
    known: set[str] = set()
    for src in cfg.get("sources") or ():
        if not isinstance(src, Mapping):
            continue
        known.update(str(c).lower() for c in (src.get("columns") or ()))
        if isinstance(mapping := src.get("mapping"), Mapping):
            known.update(str(v).lower() for v in mapping.values() if v)
    return known


def _detect_missing_columns(cfg: Mapping[str, Any], parsed: _ParsedProfile) -> list[str]:
    known = _collect_source_columns(cfg)
    if not known:
        return []
    derived = {
        m.output_column.lower() for m in (parsed.macros or ()) if m.output_column.lower() != m.input_column.lower()
    }
    available = known.union(derived)
    refs = [
        *(m.input_column for m in (parsed.macros or ())),
        *(c.output_column_name for c in (parsed.comparisons or ())),
    ]
    return sorted({col for col in refs if col.lower() not in available})


def _apply_staleness_updates(store: ProjectStore, parsed: _ParsedProfile) -> None:
    if parsed.macros is not None or parsed.libraries is not None:
        with contextlib.suppress(Exception):
            store.invalidate_normalization_artifacts(reason="Setup profile imported")
    if parsed.blocking is not None:
        with contextlib.suppress(Exception):
            if parsed.blocking:
                store.mark_stage_done("blocking", invalidate_downstream=True, reason="Setup profile imported")
            else:
                store.invalidate_downstream_stages("blocking", reason="Setup profile imported")
    if parsed.comparisons is not None:
        with contextlib.suppress(Exception):
            if parsed.comparisons:
                store.mark_stage_done("comparisons", invalidate_downstream=True, reason="Setup profile imported")
            else:
                store.invalidate_downstream_stages("comparisons", reason="Setup profile imported")
    if parsed.semantic_types is not None:
        invalidate_cache_sync("profile")
    for ns in ("tables", "charts"):
        invalidate_cache_sync(ns)


def _applied_section_names(parsed: _ParsedProfile) -> list[str]:
    sections = (
        ("macros", parsed.macros),
        ("blocking", parsed.blocking),
        ("comparisons", parsed.comparisons),
        ("libraries", parsed.libraries),
        ("semantic_types", parsed.semantic_types),
        ("deterministic_matching_rules", parsed.deterministic_rules),
    )
    return [name for name, val in sections if val is not None]


def _persist_parsed_profile(
    store: ProjectStore, syn_store: SynonymStore, parsed: _ParsedProfile
) -> tuple[dict[str, Any], int]:
    libs_imported = 0
    for entry in parsed.libraries or ():
        syn_store.create_synonym(
            category=entry["category"],
            term=entry["term"],
            canonical=entry["canonical"],
            variants=entry["variants"],
            scope="project",
        )
        libs_imported += 1

    def _mutate(cfg: dict[str, Any]) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if parsed.macros is not None:
            updates["macros"] = [m.model_dump(mode="json") for m in parsed.macros]
        if parsed.blocking is not None:
            updates["blocking"] = [b.model_dump(mode="json") for b in parsed.blocking]
        if parsed.comparisons is not None:
            updates["comparisons"] = [c.model_dump(mode="json") for c in parsed.comparisons]
        if parsed.semantic_types is not None:
            updates["semantic_types"] = dict(parsed.semantic_types)
        if parsed.deterministic_rules is not None:
            updates["deterministic_matching_rules"] = list(parsed.deterministic_rules)
        cfg.update(updates)
        return dict(cfg)

    return store.update_config(_mutate), libs_imported


@router.post("/projects/profile/import", response_model=ProjectProfileImportResponse)
def import_project_profile(
    req: ProjectProfileImportRequest, store: ProjectStore = Depends(get_current_store)
) -> ProjectProfileImportResponse:
    payload = _load_profile_payload(req)
    syn_store = SynonymStore(store)
    parsed = _extract_profile_sections(payload, req, syn_store)
    applied = _applied_section_names(parsed)
    if not applied:
        raise prob(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "EMPTY_PROFILE_IMPORT",
            "Profile JSON did not contain any enabled setup sections to import.",
            "Include at least one of macros, blocking, comparisons, libraries, or semantic_types (or a model-package JSON).",
        )
    updated_cfg, libs_imported = _persist_parsed_profile(store, syn_store, parsed)
    _apply_staleness_updates(store, parsed)
    return ProjectProfileImportResponse(
        macros_imported=len(parsed.macros or ()),
        blocking_rules_imported=len(parsed.blocking or ()),
        comparisons_imported=len(parsed.comparisons or ()),
        libraries_imported=libs_imported,
        semantic_types_imported=len(parsed.semantic_types or ()),
        deterministic_rules_imported=len(parsed.deterministic_rules or ()),
        applied_sections=applied,
        missing_columns=_detect_missing_columns(updated_cfg, parsed),
    )
