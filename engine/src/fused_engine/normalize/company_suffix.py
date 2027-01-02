"""Spillable DuckDB SQL compiler for stripping trailing corporate legal-form suffixes."""

from __future__ import annotations

from typing import Any

from fused_engine.sqlutil import sql_str

STRIP_COMPANY_SUFFIX_STEP = "strip_company_suffixes"
STRIP_COMPANY_SUFFIX_ALIASES: tuple[str, ...] = ("strip_corp_suffix", "strip_legal_suffix", "clean_company_suffixes")

_LEGAL_SUFFIX_ALT = (
    r"professional\s+limited\s+liability\s+company"
    r"|limited\s+liability\s+company"
    r"|limited\s+liability\s+co\.?"
    r"|limited\s+liability\s+partnership"
    r"|public\s+limited\s+company"
    r"|professional\s+corporation"
    r"|one\s+person\s+corporation"
    r"|one\s+person\s+corp\.?"
    r"|proprietary\s+limited"
    r"|pty\.?\s+ltd\.?"
    r"|co\.?\s*,?\s*ltd\.?"
    r"|limited\s+partnership"
    r"|gesellschaft\s+mit\s+beschr(?:a|ä)nkter\s+haftung"
    r"|soci(?:e|é)t(?:e|é)\s+par\s+actions\s+simplifi(?:e|é)e"
    r"|soci(?:e|é)t(?:e|é)\s+(?:a|à)\s+responsabilit(?:e|é)\s+limit(?:e|é)e"
    r"|soci(?:e|é)t(?:e|é)\s+anonyme"
    r"|besloten\s+vennootschap"
    r"|naamloze\s+vennootschap"
    r"|aktiengesellschaft"
    r"|ges\.?\s*m\.?\s*b\.?\s*h\.?"
    r"|g\.?\s*m\.?\s*b\.?\s*h\.?"
    r"|s\.?\s*a\.?\s*r\.?\s*l\.?"
    r"|p\.?\s*l\.?\s*l\.?\s*c\.?"
    r"|l\.?\s*l\.?\s*c\.?"
    r"|l\.?\s*l\.?\s*p\.?"
    r"|p\.?\s*l\.?\s*c\.?"
    r"|o\.?\s*p\.?\s*c\.?"
    r"|s\.?\s*a\.?\s*s\.?"
    r"|s\.?\s*p\.?\s*a\.?"
    r"|b\.?\s*v\.?"
    r"|n\.?\s*v\.?"
    r"|s\.?\s*a\.?"
    r"|a\.?\s*g\.?"
    r"|p\.?\s*c\.?"
    r"|l\.?\s*p\.?"
    r"|k\.?\s*k\.?"
    r"|incorporated"
    r"|inc\.?"
    r"|corporation"
    r"|corp\.?"
    r"|limited"
    r"|ltd\.?"
    r"|company"
    r"|co\.?"
    r"|pty\.?"
    r"|cie\.?"
    r"|oy"
    r"|ab"
)

_SUFFIX_CLAUSE_PATTERN = r"(?is)^(.+?)(?:\s*[,;\-/(&]+\s*|\s+)(?:" + _LEGAL_SUFFIX_ALT + r")[\s.,;:\-/)]*$"
_TRAILING_PUNCT_PATTERN = r"[\s,;:\-(/]+$"


def compile_strip_company_suffixes_sql(expr: str, params: dict[str, Any] | None = None) -> str:
    """Compile a spillable DuckDB expression stripping trailing corporate legal-form suffixes."""
    _ = params
    pat_sql = sql_str(_SUFFIX_CLAUSE_PATTERN)
    punct_sql = sql_str(_TRAILING_PUNCT_PATTERN)
    trimmed = f"TRIM(CAST({expr} AS VARCHAR))"
    pass1 = f"TRIM(REGEXP_REPLACE(REGEXP_REPLACE({trimmed}, {pat_sql}, '\\1'), {punct_sql}, ''))"
    pass2 = f"REGEXP_REPLACE({pass1}, {pat_sql}, '\\1')"
    return f"TRIM(REGEXP_REPLACE({pass2}, {punct_sql}, ''))"
