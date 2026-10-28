"""Pure mixed-IR value objects: no session, solver or filesystem dependency."""
from dataclasses import dataclass
from netx.domain.identity import digest


@dataclass(frozen=True)
class WordIdentity:
    name: str
    bits_lsb_first: tuple[int, ...]
    expression: str | None = None
    signed_operands: tuple[str, ...] = ()
    group_members: tuple[str, ...] = ()

    def object_id(self, target_digest):
        return digest({'target':target_digest,'name':self.name,'bits':self.bits_lsb_first,
                       'expression':self.expression,'signed':self.signed_operands,'group':self.group_members})
