"""Level 1 Consistency Gate: Port InChIKey/compartment compatibility and exact E*S=0 conservation."""

from __future__ import annotations

from biofax_agent.hypo_verify.ir.bioir_compiler import BioIRCompiler, Pass3Result
from biofax_agent.schemas.bioir import BioModelBodyDraft, FrozenBioSymbolTable


def check_level1_stoich(
    symbol_table: FrozenBioSymbolTable,
    body: BioModelBodyDraft,
) -> Pass3Result:
    compiler = BioIRCompiler()
    _, res = compiler.compile_and_seal(symbol_table, body)
    return res
