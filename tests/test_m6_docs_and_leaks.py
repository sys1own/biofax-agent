"""M6 (SIM-15): the spec / README must match the live code, and the leak scanner must enforce what the spec says it enforces."""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

from biofax_agent.schemas.errors import ExportLeakDetectedError
from biofax_agent.sim.archive_builder import find_leaks, scan_archive_for_leaks

ROOT = Path(__file__).resolve().parent.parent
SPEC = (ROOT / "docs" / "specs" / "VERIFIED_SIMULATOR_ARCHIVE_SPEC.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
SRC_SUFFIXES = {".py", ".js", ".rs", ".cpp", ".html", ".json"}
TOKEN = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")


def _documented_tokens(text: str) -> set[str]:
    """Every ALL_CAPS_WITH_UNDERSCORES token inside a backtick span (so `422 SIM_ARCHETYPE_UNSUPPORTED` counts too)."""
    return {t for span in re.findall(r"`([^`\n]+)`", text) for t in TOKEN.findall(span)}


def _code_tokens() -> set[str]:
    out: set[str] = set()
    for f in (ROOT / "biofax_agent").rglob("*"):
        if f.is_file() and f.suffix in SRC_SUFFIXES:
            out |= set(TOKEN.findall(f.read_text(encoding="utf-8", errors="ignore")))
    return out


def test_every_documented_error_code_exists_in_code() -> None:
    documented = _documented_tokens(SPEC) | _documented_tokens(README)
    not_codes = {"FORBIDDEN_CALLS", "LIVE_VERIFICATION_REPORT"}  # README names a test constant and a report file, not error codes
    missing = sorted(documented - _code_tokens() - not_codes)
    assert not missing, f"documented but absent from the code (doc drift): {missing}"
    for stale in ("VERDICT_NOT_CERTIFIED_FEASIBLE", "AUDIT_CHECKSUM_MISMATCH", "SIM_ARCHIVE_CHECKSUM_MISMATCH"):
        assert stale not in SPEC, f"{stale} was never a real error code"


def test_every_archive_error_code_the_code_raises_is_documented() -> None:
    raised: set[str] = set()
    for f in (ROOT / "biofax_agent").rglob("*.py"):
        raised |= set(re.findall(r"ArchiveAdmissionError\(\s*\"([A-Z_]+)\"", f.read_text(encoding="utf-8")))
    assert {"NOT_CERTIFIED", "AUDIT_FAILED", "ARCHIVE_TAMPERED", "ARCHIVE_STALE", "ARCHIVE_MISSING", "ARCHIVE_INCOMPLETE"} <= raised
    undocumented = sorted(c for c in raised if c not in _documented_tokens(SPEC))
    assert not undocumented, f"raised by the code but missing from the spec: {undocumented}"


def test_documented_http_mapping_matches_the_app() -> None:
    app = (ROOT / "biofax_agent" / "web" / "app.py").read_text(encoding="utf-8")
    for exc, status in (("ArchiveAdmissionError", "422"), ("SimArchetypeUnsupportedError", "422"), ("SimBuildTimeoutError", "504"), ("ExportLeakDetectedError", "409")):
        assert exc in app, exc
        assert re.search(rf"{exc}[^\n]*\n?[^\n]*{status}|{status}[^\n]*{exc}", app), f"{exc} -> {status} not found in web/app.py"
    assert "`ArchiveAdmissionError`/`SimArchetypeUnsupportedError` -> 422, `SimBuildTimeoutError` -> 504, `ExportLeakDetectedError` -> 409" in SPEC


def test_readme_no_longer_claims_rust_cpp20_are_unimplemented_or_names_retired_models() -> None:
    assert "not implemented" not in README.lower() or "501" not in README
    assert "Standalone Rust and C++20 simulators are **not implemented**" not in README
    assert "deepseek-v4-pro" in README and "deepseek-flash" in README and "PROVIDER_TRUNCATED" in README
    assert "sim_rust.zip" in README and "--locked" in README and "SIM_TARGET_NOT_BUILT" in README
    assert "still answers `501`" not in SPEC


@pytest.mark.parametrize("literal", ["/home/", "/Users/", "/root/", "/tmp/", "/content/", "file://", "C:\\Users\\"])
def test_documented_host_path_literals_are_flagged(literal: str) -> None:
    assert find_leaks({"x.txt": f"see {literal}secret".encode()}), literal
    assert f"`{literal.rstrip(chr(92))}" in SPEC.replace("\\\\", "\\") or literal in SPEC


@pytest.mark.parametrize(
    "payload",
    [b"DEEPSEEK_API_KEY=", b"export DEEPSEEK_API_KEY=abc", b"ANTHROPIC_API_KEY = x", b"GITHUB_TOKEN=ghp", b"OPENAI_API_KEY=", b"sk-" + b"a" * 24, b"-----BEGIN PRIVATE KEY-----"],
)
def test_provider_credential_assignments_are_flagged_even_when_empty(payload: bytes) -> None:
    assert find_leaks({"env.sh": payload}), payload
    assert "DEEPSEEK_API_KEY=" in SPEC


def test_workspace_literals_are_flagged_in_text_and_binary_members(tmp_path: Path) -> None:
    ws = "/srv/lab/projects/proj_secret_workspace"
    z = tmp_path / "sim.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("bin/tool", b"\x7fELF\x00" + ws.encode() + b"\x00")
    with pytest.raises(ExportLeakDetectedError) as exc:
        scan_archive_for_leaks(z, [ws])
    assert "proj_secret_workspace" in str(exc.value) and not z.exists()  # a tainted archive is unlinked
    ok = tmp_path / "clean.zip"
    with zipfile.ZipFile(ok, "w") as zf:
        zf.writestr("README.md", "clean")
    scan_archive_for_leaks(ok, [ws])
    assert ok.exists()


def test_service_passes_workspace_packs_and_home_literals_to_the_scanner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from biofax_agent.service.sim_archive_service import _workspace_literals

    monkeypatch.setenv("HOME", "/home/someone")
    pdir = tmp_path / "projects" / "proj_1"
    pdir.mkdir(parents=True)
    packs = tmp_path / "packs"
    lits = _workspace_literals(pdir, packs)
    assert str(pdir.resolve()) in lits and str(pdir.resolve().parent) in lits and str(packs) in lits and "/home/someone" in lits
