"""Render a scalar patch after removing a set of output cuts."""
from netx.eco.functional import vid


def project(patch, retained):
    """Keep the requested repairs and only the gate cones driving them."""
    outputs = {word.bits[0]: word.name for word in patch.out_words
               if word.bits[0] in retained}
    if not outputs or set(outputs) != set(retained):
        raise ValueError('projection must retain a nonempty subset of patch outputs')
    removed = {word.name for word in patch.out_words if word.bits[0] not in retained}
    needed, gates = patch.fanin_cone(list(outputs))
    inputs = {}
    for word in patch.in_words:
        bit = word.bits[0]
        if bit not in needed:
            continue
        name = word.name
        # Restore a bare original name when it is no longer a repair target.
        inputs[bit] = name[:-3] if name.endswith('_in') and name[:-3] in removed else name
    names = {**outputs, **inputs}
    reserved = set(names.values())
    if len(reserved) != len(names):
        raise ValueError('projected port names collide')
    ports = list(names.values())
    wires = []

    def ref(bit):
        if bit == patch.const0:
            return "1'b0"
        if bit == patch.const1:
            return "1'b1"
        if bit not in names:
            name = f'netx_project_{bit}'
            while name in reserved:
                name += '_'
            names[bit] = name
            reserved.add(name)
            wires.append(name)
        return vid(names[bit])

    # Unnamed instances avoid a name collision with any original identifier.
    body = [f'  {gate.kind} ({", ".join(map(ref, (gate.out, *gate.ins)))});'
            for gate in gates]
    lines = ['module top_eco(' + ', '.join(map(vid, ports)) + ');']
    lines += [f'  output {vid(name)};' for name in outputs.values()]
    lines += [f'  input {vid(name)};' for name in inputs.values()]
    lines += [f'  wire {vid(name)};' for name in wires]
    return '\n'.join([*lines, *body, 'endmodule', ''])
