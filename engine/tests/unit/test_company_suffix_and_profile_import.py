"""Unit and API tests for strip_company_suffixes macro step and project setup profile import."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import duckdb
import pytest
from fastapi.testclient import TestClient

from fused_engine.app import create_app
from fused_engine.normalize import (
    STEP_ALIASES,
    STEP_REGISTRY,
    MacroCompiler,
    is_array_step,
    normalize_step_type,
    preview_macro_transformations,
)
from fused_engine.profile import get_recommended_normalizations
from fused_engine.schemas import MacroDefinition, MacroStep

if TYPE_CHECKING:
    from pathlib import Path


def test_strip_company_suffixes_registry_aliases_and_sql() -> None:
    """Verify strip_company_suffixes is registered with aliases and compiles spillable DuckDB SQL."""
    assert "strip_company_suffixes" in STEP_REGISTRY
    for alias in ("strip_corp_suffix", "strip_legal_suffix", "clean_company_suffixes"):
        assert STEP_ALIASES[alias] == "strip_company_suffixes"
        assert normalize_step_type(alias) == "strip_company_suffixes"
    assert is_array_step("strip_company_suffixes") is False

    macro = MacroDefinition(
        id="m_corp",
        name="Strip legal suffixes",
        input_column="company_name",
        output_column="company_name",
        steps=[MacroStep(type="strip_company_suffixes")],
    )
    sql = MacroCompiler.compile(macro)
    assert sql.endswith("AS VARCHAR)")
    assert "strip_company_suffixes" not in sql

    recs = get_recommended_normalizations("company_name")
    assert "strip_dba_boilerplate" in recs
    assert "strip_company_suffixes" in recs


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme, Inc.", "Acme"),
        ("Globex LLC", "Globex"),
        ("Initech Corp.", "Initech"),
        ("Umbrella Ltd.", "Umbrella"),
        ("Siemens GmbH", "Siemens"),
        ("Acme Pty. Ltd.", "Acme"),
        ("Manila Holdings OPC", "Manila Holdings"),
        ("Societe Generale S.A.", "Societe Generale"),
        ("Smith & Co.", "Smith"),
        ("AT&T Inc.", "AT&T"),
        ("Acme (LLC)", "Acme"),
        ("Beta Corp., Ltd.", "Beta"),
        ("Gamma Co., Inc.", "Gamma"),
        ("Delta Limited Liability Company", "Delta"),
        ("Epsilon Public Limited Company", "Epsilon"),
        ("Inc.", "Inc."),
        ("LLC", "LLC"),
        ("Incorporated Solutions", "Incorporated Solutions"),
        ("Acme Sales", "Acme Sales"),
        ("", ""),
        (None, None),
    ],
)
def test_strip_company_suffixes_duckdb_execution(raw: str | None, expected: str | None) -> None:
    """Verify strip_company_suffixes strips trailing legal forms safely without blanking standalone tokens."""
    macro = MacroDefinition(
        id="m_corp_exec",
        name="Strip corp",
        input_column="org",
        output_column="org",
        steps=[MacroStep(type="strip_company_suffixes")],
    )
    con = duckdb.connect(":memory:")
    try:
        res = preview_macro_transformations(macro=macro, sample_values=[raw], con=con)
        assert res.output_values == [expected]
    finally:
        con.close()


def test_strip_company_suffixes_chained_with_dba() -> None:
    """Verify strip_dba_boilerplate + strip_company_suffixes cleans real-world org names end-to-end."""
    macro = MacroDefinition(
        id="m_org_chain",
        name="Clean org",
        input_column="org",
        output_column="org",
        steps=[
            MacroStep(type="strip_dba_boilerplate"),
            MacroStep(type="strip_company_suffixes"),
            MacroStep(type="upper"),
        ],
    )
    con = duckdb.connect(":memory:")
    try:
        res = preview_macro_transformations(
            macro=macro,
            sample_values=["Ayala Land Corp., DBA Ayala Malls", "Northwind Trading Co., Ltd. T/A Northwind", None],
            con=con,
        )
        assert res.output_values == ["AYALA LAND", "NORTHWIND TRADING", None]
    finally:
        con.close()


def _auth_headers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    monkeypatch.setenv("FUSED_TOKEN", "test-profile-import-token")
    monkeypatch.setenv("FUSED_DATA_DIR", str(tmp_path / "fuse_data"))
    return {"Authorization": "Bearer test-profile-import-token"}


def _sample_profile_payload() -> dict[str, object]:
    return {
        "macros": [
            {
                "id": "m_org",
                "name": "Clean org_name",
                "input_column": "org_name",
                "output_column": "org_name",
                "steps": [
                    {"type": "trim", "params": {}, "enabled": True},
                    {"type": "strip_dba_boilerplate", "params": {}, "enabled": True},
                    {"type": "strip_company_suffixes", "params": {}, "enabled": True},
                    {"type": "lower", "params": {}, "enabled": True},
                ],
            }
        ],
        "blocking": [
            {
                "id": "br_org",
                "rule_sql": 'l."org_name" = r."org_name"',
                "description": "Exact org_name",
                "enabled": True,
            }
        ],
        "comparisons": [
            {
                "output_column_name": "org_name",
                "comparison_description": "Org name comparison",
                "comparison_levels": [
                    {
                        "sql_condition": '"org_name_l" IS NULL OR "org_name_r" IS NULL',
                        "label": "Null",
                        "is_null_level": True,
                    },
                    {"sql_condition": '"org_name_l" = "org_name_r"', "label": "Exact match"},
                    {"sql_condition": "ELSE", "label": "All other comparisons"},
                ],
            }
        ],
        "libraries": [
            {
                "category": "company_suffixes",
                "term": "phils",
                "canonical": "Philippines",
                "variants": ["phils", "phil."],
            }
        ],
        "semantic_types": {"org_name": "company_name"},
        "deterministic_matching_rules": ['l."org_name" = r."org_name"'],
    }


def test_profile_import_inline_and_model_package_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify inline profile import and model-package round-trip import into a second project."""
    headers = _auth_headers(monkeypatch, tmp_path)
    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r1 = client.post("/api/v1/projects/create", json={"name": "Source", "path": "proj_src"}, headers=headers)
        assert r1.status_code == 200, r1.text

        imp = client.post(
            "/api/v1/projects/profile/import", json={"profile": _sample_profile_payload()}, headers=headers
        )
        assert imp.status_code == 200, imp.text
        body = imp.json()
        assert body["macros_imported"] == 1
        assert body["blocking_rules_imported"] == 1
        assert body["comparisons_imported"] == 1
        assert body["libraries_imported"] == 1
        assert body["semantic_types_imported"] == 1
        assert body["deterministic_rules_imported"] == 1
        assert set(body["applied_sections"]) == {
            "macros",
            "blocking",
            "comparisons",
            "libraries",
            "semantic_types",
            "deterministic_matching_rules",
        }

        pkg_res = client.get("/api/v1/outputs/model-package", headers=headers)
        assert pkg_res.status_code == 200, pkg_res.text
        pkg = pkg_res.json()

        pkg_file = tmp_path / "exported_model_package.json"
        pkg_file.write_text(json.dumps(pkg), encoding="utf-8")

        r2 = client.post("/api/v1/projects/create", json={"name": "Target", "path": "proj_dst"}, headers=headers)
        assert r2.status_code == 200, r2.text

        imp2 = client.post("/api/v1/projects/profile/import", json={"file_path": str(pkg_file)}, headers=headers)
        assert imp2.status_code == 200, imp2.text
        body2 = imp2.json()
        assert body2["macros_imported"] == 1
        assert body2["blocking_rules_imported"] == 1
        assert body2["comparisons_imported"] == 1
        assert body2["libraries_imported"] == 1

        cfg_res = client.get("/api/v1/projects/config", headers=headers)
        assert cfg_res.status_code == 200
        cfg = cfg_res.json()
        assert len(cfg["macros"]) == 1
        assert len(cfg["blocking"]) == 1
        assert len(cfg["comparisons"]) == 1
        assert any(lib["term"] == "phils" for lib in cfg["libraries"])


def test_profile_import_selective_flags_missing_cols_and_atomic_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify selective toggles, missing-column detection, and atomic rollback on validation errors."""
    headers = _auth_headers(monkeypatch, tmp_path)
    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1") as client:
        r_sel = client.post("/api/v1/projects/create", json={"name": "Sel", "path": "proj_sel"}, headers=headers)
        assert r_sel.status_code == 200, r_sel.text

        csv_path = tmp_path / "sample.csv"
        csv_path.write_text("id,other_col\n1,hello\n2,world\n", encoding="utf-8")
        from fused_engine.api.deps import get_optional_store
        from fused_engine.ingest import IngestPipeline

        active_store = get_optional_store()
        assert active_store is not None
        IngestPipeline(active_store).ingest_source(source_name="s1", file_path=csv_path, unique_id_col="id")

        # Selective import: only blocking + macros, skip comparisons & libraries
        sel = client.post(
            "/api/v1/projects/profile/import",
            json={
                "profile": _sample_profile_payload(),
                "import_macros": True,
                "import_blocking": True,
                "import_comparisons": False,
                "import_libraries": False,
                "import_semantic_types": False,
            },
            headers=headers,
        )
        assert sel.status_code == 200, sel.text
        sel_body = sel.json()
        assert sel_body["macros_imported"] == 1
        assert sel_body["blocking_rules_imported"] == 1
        assert sel_body["comparisons_imported"] == 0
        assert sel_body["libraries_imported"] == 0
        assert sel_body["missing_columns"] == ["org_name"]

        # Error cases
        assert client.post("/api/v1/projects/profile/import", json={}, headers=headers).status_code == 400
        assert client.post("/api/v1/projects/profile/import", json={"profile": {}}, headers=headers).status_code == 422

        bad_txt = tmp_path / "bad.txt"
        bad_txt.write_text("{}", encoding="utf-8")
        assert (
            client.post(
                "/api/v1/projects/profile/import", json={"file_path": str(bad_txt)}, headers=headers
            ).status_code
            == 400
        )

        # Atomic rejection: invalid blocking rule must not overwrite previously imported valid macros
        bad_payload = _sample_profile_payload()
        bad_payload["blocking"] = [{"id": "bad", "rule_sql": "1 = 1"}]
        bad_res = client.post("/api/v1/projects/profile/import", json={"profile": bad_payload}, headers=headers)
        assert bad_res.status_code == 400
        cfg = client.get("/api/v1/projects/config", headers=headers).json()
        assert len(cfg["blocking"]) == 1
        assert cfg["blocking"][0]["id"] == "br_org"
