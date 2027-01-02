"""Unit and API tests for strip_company_suffixes macro step and project setup profile import."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest
from fastapi.testclient import TestClient

from fused_engine.api.routers.projects_crud.profile_import import import_project_profile
from fused_engine.app import create_app
from fused_engine.errors import FuseProblemError
from fused_engine.normalize import (
    STEP_ALIASES,
    STEP_REGISTRY,
    MacroCompiler,
    is_array_step,
    normalize_step_type,
    preview_macro_transformations,
)
from fused_engine.profile import get_recommended_normalizations
from fused_engine.schemas import MacroDefinition, MacroStep, ProjectProfileImportRequest
from fused_engine.storage.store import ProjectStore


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


def _make_memory_store() -> ProjectStore:
    store = ProjectStore(":memory:", in_memory=True)
    store.initialize_layout("Profile Import Direct Unit")
    return store


def _req(profile: dict[str, Any] | None = None, **kwargs: Any) -> ProjectProfileImportRequest:
    return ProjectProfileImportRequest(profile=profile, **kwargs)


def test_profile_import_file_path_and_size_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify file path validation, extension checks, and exact 10 MB size boundary."""
    store = _make_memory_store()
    try:
        with pytest.raises(FuseProblemError) as exc_ws:
            import_project_profile(_req(file_path="   "), store=store)
        assert exc_ws.value.status_code == 400
        assert exc_ws.value.code == "MISSING_PROFILE_SOURCE"

        for bad_name in ("bad.csv", "bad.txt"):
            bad_path = tmp_path / bad_name
            bad_path.write_text("{}", encoding="utf-8")
            with pytest.raises(FuseProblemError) as exc_ext:
                import_project_profile(_req(file_path=str(bad_path)), store=store)
            assert exc_ext.value.status_code == 400
            assert exc_ext.value.code == "UNSUPPORTED_FORMAT"

        ok_upper = tmp_path / "VALID.JSON"
        ok_upper.write_text(json.dumps({"semantic_types": {"org_name": "company_name"}}), encoding="utf-8")
        orig_stat = Path.stat

        def _stat_with_size(size: int) -> Any:
            def _fake(self: Path, *args: Any, **kwargs: Any) -> Any:
                real = orig_stat(self, *args, **kwargs)
                return SimpleNamespace(st_size=size, st_mode=real.st_mode) if self == ok_upper else real

            return _fake

        monkeypatch.setattr(Path, "stat", _stat_with_size(10_485_760))
        res_exact = import_project_profile(_req(file_path=str(ok_upper)), store=store)
        assert res_exact.semantic_types_imported == 1

        monkeypatch.setattr(Path, "stat", _stat_with_size(10_485_761))
        with pytest.raises(FuseProblemError) as exc_big:
            import_project_profile(_req(file_path=str(ok_upper)), store=store)
        assert exc_big.value.status_code == 422
        assert exc_big.value.code == "PROFILE_TOO_LARGE"
    finally:
        store.close()


def test_profile_import_file_json_and_io_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify malformed JSON, invalid UTF-8, non-object JSON root, and OSError handling."""
    store = _make_memory_store()
    try:
        bad_json = tmp_path / "broken.json"
        bad_json.write_text("{not-json", encoding="utf-8")
        bad_utf8 = tmp_path / "bad_utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        arr_json = tmp_path / "array.json"
        arr_json.write_text("[1, 2, 3]", encoding="utf-8")

        for p in (bad_json, bad_utf8, arr_json):
            with pytest.raises(FuseProblemError) as exc:
                import_project_profile(_req(file_path=str(p)), store=store)
            assert exc.value.status_code == 422
            assert exc.value.code == "INVALID_PROFILE_JSON"

        ok_file = tmp_path / "io_err.json"
        ok_file.write_text("{}", encoding="utf-8")
        orig_read_text = Path.read_text

        def _read_oserror(self: Path, *args: Any, **kwargs: Any) -> str:
            if self == ok_file:
                raise OSError("disk read failure")
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _read_oserror)
        with pytest.raises(FuseProblemError) as exc_io:
            import_project_profile(_req(file_path=str(ok_file)), store=store)
        assert exc_io.value.status_code == 422
        assert exc_io.value.code == "INVALID_PROFILE_JSON"
    finally:
        store.close()


def test_profile_import_macros_and_blocking_parsers() -> None:
    """Verify macro and blocking parser validation errors and coercion edge cases."""
    store = _make_memory_store()
    try:
        with pytest.raises(FuseProblemError) as exc_m1:
            import_project_profile(_req({"macros": "bad"}), store=store)
        assert exc_m1.value.status_code == 422
        assert exc_m1.value.code == "INVALID_PROFILE_MACROS"

        with pytest.raises(FuseProblemError) as exc_m2:
            import_project_profile(
                _req({"macros": [{"id": 123, "name": "n", "input_column": "a", "output_column": "b", "steps": 9}]}),
                store=store,
            )
        assert exc_m2.value.status_code == 422
        assert exc_m2.value.code == "INVALID_PROFILE_MACROS"
        assert "valid string" in str(exc_m2.value.detail)

        bad_blockings: tuple[Any, ...] = ("bad", [123], [{"id": "b1", "rule_sql": ""}])
        for bad_blk in bad_blockings:
            with pytest.raises(FuseProblemError) as exc_b:
                import_project_profile(_req({"blocking": bad_blk}), store=store)
            assert exc_b.value.status_code == 422
            assert exc_b.value.code == "INVALID_PROFILE_BLOCKING"

        blk_res = import_project_profile(
            _req(
                {
                    "blocking": [
                        {
                            "id": "br_custom",
                            "rule_sql": 'l."a" = r."a"',
                            "description": "Custom desc",
                            "enabled": False,
                            "arrays_to_explode": ["tags", "aliases"],
                        },
                        '  l."b" = r."b"  ',
                        {"blocking_rule": 'l."c" = r."c"', "arrays_to_explode": "not_a_list"},
                        'l."d" = r."d"',
                    ]
                }
            ),
            store=store,
        )
        assert blk_res.blocking_rules_imported == 4
        saved_blk = store.read_config()["blocking"]
        assert saved_blk[0]["id"] == "br_custom"
        assert saved_blk[0]["description"] == "Custom desc"
        assert saved_blk[0]["enabled"] is False
        assert saved_blk[0]["arrays_to_explode"] == ["tags", "aliases"]
        assert saved_blk[1]["id"] == "imported_br_2"
        assert saved_blk[1]["rule_sql"] == 'l."b" = r."b"'
        assert saved_blk[1]["enabled"] is True
        assert saved_blk[2]["id"] == "imported_br_3"
        assert saved_blk[2]["rule_sql"] == 'l."c" = r."c"'
        assert saved_blk[2]["description"] == ""
        assert saved_blk[2]["enabled"] is True
        assert saved_blk[2]["arrays_to_explode"] is None
        assert saved_blk[3]["id"] == "imported_br_4"
    finally:
        store.close()


def test_profile_import_comparisons_parser_and_level_coercion() -> None:
    """Verify comparison validation errors and level coercions (labels, TF adjustment, probability bounds)."""
    store = _make_memory_store()
    try:
        bad_cmps: tuple[Any, ...] = (
            "bad",
            ["not_dict"],
            [{"output_column_name": "x", "comparison_levels": [42]}],
            [{"output_column_name": "x", "comparison_levels": [{}]}],
        )
        for bad_cmp in bad_cmps:
            with pytest.raises(FuseProblemError) as exc_c:
                import_project_profile(_req({"comparisons": bad_cmp}), store=store)
            assert exc_c.value.status_code == 422
            assert exc_c.value.code == "INVALID_PROFILE_COMPARISONS"

        cmp_res = import_project_profile(
            _req(
                {
                    "comparisons": [
                        {
                            "output_column_name": "org_name",
                            "comparison_description": "Exact + TF",
                            "comparison_levels": [
                                {
                                    "sql_condition": '"org_name_l" IS NULL OR "org_name_r" IS NULL',
                                    "label_for_charts": "Null chart label",
                                    "is_null_level": True,
                                    "m_probability": 0.0,
                                    "u_probability": 1.0,
                                    "extra_ignored": "drop_me",
                                },
                                {
                                    "sql_condition": '"org_name_l" = "org_name_r"',
                                    "label": "Keep explicit",
                                    "label_for_charts": "Ignored chart label",
                                    "tf_adjustment_column": "org_name",
                                    "m_probability": 0.5,
                                    "u_probability": 0.25,
                                },
                                {
                                    "sql_condition": 'LOWER("org_name_l") = LOWER("org_name_r")',
                                    "label": "Lower match",
                                    "tf_adjustment": False,
                                    "tf_adjustment_column": "org_name",
                                    "m_probability": -0.2,
                                    "u_probability": 1.5,
                                },
                                {"sql_condition": "ELSE", "m_probability": None, "u_probability": None},
                            ],
                        },
                        {
                            "output_column_name": "city",
                            "comparison_levels": [
                                {"sql_condition": '"city_l" IS NULL OR "city_r" IS NULL', "is_null_level": True},
                                {"sql_condition": '"city_l" = "city_r"', "label": "Exact"},
                                {"sql_condition": "ELSE", "label": "Else"},
                            ],
                        },
                    ]
                }
            ),
            store=store,
        )
        assert cmp_res.comparisons_imported == 2
        saved_cmps = store.read_config()["comparisons"]
        assert saved_cmps[0]["comparison_description"] == "Exact + TF"
        assert saved_cmps[1]["comparison_description"] == ""
        lv0, lv1, lv2, lv3 = saved_cmps[0]["comparison_levels"]
        assert lv0["label"] == "Null chart label"
        assert lv0["m_probability"] is None
        assert lv0["u_probability"] is None
        assert "extra_ignored" not in lv0
        assert lv1["label"] == "Keep explicit"
        assert lv1["tf_adjustment"] is True
        assert lv1["m_probability"] == pytest.approx(0.5)
        assert lv1["u_probability"] == pytest.approx(0.25)
        assert lv2["tf_adjustment"] is False
        assert lv2["m_probability"] is None
        assert lv2["u_probability"] is None
        assert lv3["tf_adjustment"] is False
        assert lv3["label"] == ""
    finally:
        store.close()


def test_profile_import_libraries_semantic_and_deterministic_parsers() -> None:
    """Verify libraries, semantic types, and deterministic rules parsing and error handling."""
    from fused_engine.libraries import SynonymStore

    store = _make_memory_store()
    try:
        bad_libs: tuple[Any, ...] = (
            "bad",
            ["not_dict"],
            [{"category": "", "term": "t", "canonical": "c"}],
            [{"category": "cat", "term": "", "canonical": "c"}],
            [{"category": "cat", "term": "t", "canonical": ""}],
        )
        for bad_lib in bad_libs:
            with pytest.raises(FuseProblemError) as exc_l:
                import_project_profile(_req({"libraries": bad_lib}), store=store)
            assert exc_l.value.status_code == 422
            assert exc_l.value.code == "INVALID_PROFILE_LIBRARIES"

        lib_res = import_project_profile(
            _req(
                {
                    "libraries": None,
                    "libraries_snapshot": [
                        {"category": "org", "term": "t1", "canonical": "C1", "variants": [" v1 ", " ", "v2"]},
                        {"category": "org", "term": "t2", "canonical": "C2", "variants": "not_a_list"},
                    ],
                }
            ),
            store=store,
        )
        assert lib_res.libraries_imported == 2
        entries, total = SynonymStore(store).list_synonyms(scope="project")
        assert total == 2
        syns = {s.term: s for s in entries}
        assert syns["t1"].variants_json == ["v1", "v2"]
        assert syns["t2"].variants_json == []

        with pytest.raises(FuseProblemError) as exc_s1:
            import_project_profile(_req({"semantic_types": ["bad"]}), store=store)
        assert exc_s1.value.status_code == 422
        assert exc_s1.value.code == "INVALID_PROFILE_SEMANTIC_TYPES"

        with pytest.raises(FuseProblemError) as exc_s2:
            import_project_profile(_req({"semantic_types": {"bad\x00col": "company_name"}}), store=store)
        assert exc_s2.value.status_code == 400

        sem_res = import_project_profile(
            _req(
                {
                    "semantic_types": {
                        "": "company_name",
                        "skip_val": "  ",
                        "org_name": "company_name",
                        "src_a.good_col": "person_name",
                    }
                }
            ),
            store=store,
        )
        assert sem_res.semantic_types_imported == 2
        assert store.read_config()["semantic_types"] == {"org_name": "company_name", "src_a.good_col": "person_name"}

        with pytest.raises(FuseProblemError) as exc_d1:
            import_project_profile(_req({"deterministic_matching_rules": "bad"}), store=store)
        assert exc_d1.value.status_code == 422

        with pytest.raises(FuseProblemError) as exc_d2:
            import_project_profile(_req({"deterministic_matching_rules": ["1 = 1"]}), store=store)
        assert exc_d2.value.status_code == 400
        assert exc_d2.value.code == "INVALID_BLOCKING_RULE"

        det_res = import_project_profile(
            _req({"deterministic_matching_rules": ["  ", 'l."a" = r."a"', 'l."b" = r."b"']}), store=store
        )
        assert det_res.deterministic_rules_imported == 2
        assert store.read_config()["deterministic_matching_rules"] == ['l."a" = r."a"', 'l."b" = r."b"']
    finally:
        store.close()


def test_profile_import_extraction_and_missing_columns() -> None:
    """Verify fallback extraction keys, selective toggles, and derived/overlapping missing-column logic."""
    store = _make_memory_store()
    try:

        def _set_sources(cfg: dict[str, Any]) -> None:
            cfg["sources"] = [
                "non_mapping_entry",
                {"columns": None, "mapping": "not_mapping"},
                {"columns": ["ID", "Raw_Name"], "mapping": {"src": "Mapped_Col", "empty": ""}},
            ]

        store.update_config(_set_sources)
        res_nonmap = import_project_profile(
            _req(
                {
                    "splink_settings": "not_a_dict",
                    "macros": None,
                    "macros_config": [
                        {
                            "id": "m1",
                            "name": "Derive lower name",
                            "input_column": "raw_name",
                            "output_column": "a_derived",
                            "steps": [{"type": "lower"}],
                        },
                        {
                            "id": "m2",
                            "name": "Derive z name",
                            "input_column": "raw_name",
                            "output_column": "z_derived",
                            "steps": [{"type": "upper"}],
                        },
                        {
                            "id": "m3",
                            "name": "Overlap known",
                            "input_column": "raw_name",
                            "output_column": "mapped_col",
                            "steps": [{"type": "trim"}],
                        },
                        {
                            "id": "m4",
                            "name": "In-place missing",
                            "input_column": "MISSING_SAME_1",
                            "output_column": "MISSING_SAME_1",
                            "steps": [{"type": "trim"}],
                        },
                    ],
                    "comparisons": [
                        {
                            "output_column_name": col,
                            "comparison_levels": [
                                {"sql_condition": f'"{col}_l" = "{col}_r"', "label": "Eq"},
                                {"sql_condition": "ELSE", "label": "Else"},
                            ],
                        }
                        for col in ("a_derived", "z_derived", "mapped_col", "missing_cmp")
                    ],
                },
                import_semantic_types=False,
            ),
            store=store,
        )
        assert res_nonmap.macros_imported == 4
        assert res_nonmap.comparisons_imported == 4
        assert res_nonmap.missing_columns == ["MISSING_SAME_1", "missing_cmp"]
        assert set(res_nonmap.applied_sections) == {"macros", "comparisons"}

        splink_only: dict[str, Any] = {
            "splink_settings": {
                "blocking_rules_to_generate_predictions": ['l."id" = r."id"'],
                "comparisons": [
                    {
                        "output_column_name": "id",
                        "comparison_levels": [
                            {"sql_condition": '"id_l" = "id_r"', "label": "Eq"},
                            {"sql_condition": "ELSE", "label": "Else"},
                        ],
                    }
                ],
            },
            "deterministic_matching_rules": ['l."id" = r."id"'],
            "semantic_types": {"id": "identifier"},
        }
        res_skip = import_project_profile(
            _req(splink_only, import_blocking=False, import_comparisons=True, import_semantic_types=False), store=store
        )
        assert res_skip.blocking_rules_imported == 0
        assert res_skip.deterministic_rules_imported == 0
        assert res_skip.comparisons_imported == 1
        assert res_skip.semantic_types_imported == 0
        assert res_skip.missing_columns == []
    finally:
        store.close()


def test_profile_import_staleness_and_cache_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify exact stage staleness and cache invalidation calls for every imported section."""
    store = _make_memory_store()
    try:
        invalidated_ns: list[str] = []
        monkeypatch.setattr(
            "fused_engine.api.routers.projects_crud.profile_import.invalidate_cache_sync", invalidated_ns.append
        )
        norm_spy = MagicMock()
        done_spy = MagicMock()
        down_spy = MagicMock()
        monkeypatch.setattr(store, "invalidate_normalization_artifacts", norm_spy)
        monkeypatch.setattr(store, "mark_stage_done", done_spy)
        monkeypatch.setattr(store, "invalidate_downstream_stages", down_spy)

        import_project_profile(_req({"semantic_types": {"id": "identifier"}}), store=store)
        norm_spy.assert_not_called()
        done_spy.assert_not_called()
        down_spy.assert_not_called()
        assert invalidated_ns == ["profile", "tables", "charts"]

        invalidated_ns.clear()
        import_project_profile(_req({"libraries": [{"category": "c", "term": "t", "canonical": "C"}]}), store=store)
        norm_spy.assert_called_once()
        assert invalidated_ns == ["tables", "charts"]

        norm_spy.reset_mock()
        import_project_profile(
            _req(
                {
                    "blocking": ['l."id" = r."id"'],
                    "comparisons": [
                        {
                            "output_column_name": "id",
                            "comparison_levels": [
                                {"sql_condition": '"id_l" = "id_r"', "label": "Eq"},
                                {"sql_condition": "ELSE", "label": "Else"},
                            ],
                        }
                    ],
                }
            ),
            store=store,
        )
        norm_spy.assert_not_called()
        assert done_spy.call_count == 2
        assert done_spy.call_args_list[0].args == ("blocking",)
        assert done_spy.call_args_list[0].kwargs["invalidate_downstream"] is True
        assert done_spy.call_args_list[1].args == ("comparisons",)
        assert done_spy.call_args_list[1].kwargs["invalidate_downstream"] is True
        down_spy.assert_not_called()

        done_spy.reset_mock()
        import_project_profile(_req({"macros": [], "blocking": [], "comparisons": []}), store=store)
        norm_spy.assert_called_once()
        done_spy.assert_not_called()
        assert [c.args for c in down_spy.call_args_list] == [("blocking",), ("comparisons",)]
    finally:
        store.close()
