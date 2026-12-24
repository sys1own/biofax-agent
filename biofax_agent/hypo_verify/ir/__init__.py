"""Frozen Core IR contracts and 3-pass BioIR compiler."""

from biofax_agent.hypo_verify.ir.bioir_compiler import BioIRCompiler, Pass3Result
from biofax_agent.hypo_verify.ir.capabilities import CERTIFIED_PROOF_MODES, UniversalArchetype
from biofax_agent.hypo_verify.ir.unit_algebra import UNIT_REGISTRY, BioUnit

__all__ = [
    "BioIRCompiler",
    "BioUnit",
    "CERTIFIED_PROOF_MODES",
    "Pass3Result",
    "UNIT_REGISTRY",
    "UniversalArchetype",
]
