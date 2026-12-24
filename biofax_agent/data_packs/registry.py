"""Default registry for the bundled offline prototype data packs."""

from __future__ import annotations

from pathlib import Path

from biofax_agent.data_packs.loader import DataPackLoader
from biofax_agent.schemas.bioir import ALLOWLISTED_CHASSIS_PROFILES

ALLOWLISTED_PROFILES = ALLOWLISTED_CHASSIS_PROFILES
BUNDLED_PACKS_DIR = Path(__file__).resolve().parent / "bundled"

_DEFAULT_LOADER: DataPackLoader | None = None


def get_default_loader() -> DataPackLoader:
    global _DEFAULT_LOADER
    if _DEFAULT_LOADER is None:
        _DEFAULT_LOADER = DataPackLoader(BUNDLED_PACKS_DIR)
    return _DEFAULT_LOADER
