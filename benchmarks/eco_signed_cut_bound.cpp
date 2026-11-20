#include <array>
#include <cstdint>
#include <iostream>
#include <limits>
#include <vector>

using Mask = std::uint64_t;
constexpr unsigned MAX_BATCHES = 32;

struct Gate {
    unsigned type;
    unsigned out;
    unsigned left;
    unsigned right;
};

struct Batch {
    Mask mask;
    Mask low;
    std::array<Mask, 3> forced;
    std::vector<Mask> inputs;
    std::vector<Mask> expected;
};

struct SampledCircuit {
    std::vector<Mask> raw;
    std::vector<Mask> live;
    Mask accepted;
};

bool covered(Mask values, Mask low) {
    // Each byte contains the eight values for one original input assignment.
    // Its low bit must see at least one matching value after these shifts.
    values |= values >> 4;
    values |= values >> 2;
    values |= values >> 1;
    return (values & low) == low;
}

bool evaluate(
    const std::array<unsigned, 3>& sites, const std::vector<Gate>& gates,
    const std::vector<unsigned>& inputs, const std::vector<unsigned>& outputs,
    const Batch& batch, SampledCircuit& circuit
) {
    auto& value = circuit.live;
    value[0] = 0;
    value[1] = batch.mask;
    circuit.raw[0] = 0;
    circuit.raw[1] = batch.mask;
    for (unsigned index = 0; index < inputs.size(); ++index) {
        value[inputs[index]] = batch.inputs[index];
        circuit.raw[inputs[index]] = batch.inputs[index];
    }
    for (unsigned index = 0; index < sites.size(); ++index) {
        value[sites[index]] = batch.forced[index];
    }
    for (const Gate& gate : gates) {
        const Mask a = value[gate.left];
        const Mask b = value[gate.right];
        Mask result;
        switch (gate.type) {
            case 0: result = a; break;
            case 1: result = a ^ batch.mask; break;
            case 2: result = a & b; break;
            case 3: result = a | b; break;
            case 4: result = a ^ b; break;
            case 5: result = a ^ b ^ batch.mask; break;
            default: return false;
        }
        circuit.raw[gate.out] = result;
        if (gate.out != sites[0] && gate.out != sites[1] && gate.out != sites[2]) {
            value[gate.out] = result;
        }
    }
    Mask accepted = batch.mask;
    for (unsigned index = 0; index < outputs.size(); ++index) {
        accepted &= ~(value[outputs[index]] ^ batch.expected[index]);
    }
    circuit.accepted = accepted;
    return covered(accepted, batch.low);
}

struct Candidate {
    unsigned dependencies;
    std::array<Mask, MAX_BATCHES> ok;
};

bool acyclic(const std::array<unsigned, 3>& dependencies) {
    unsigned remaining = 7;
    while (remaining) {
        unsigned ready = 0;
        for (unsigned index = 0; index < dependencies.size(); ++index) {
            const unsigned bit = 1U << index;
            if ((remaining & bit) && !(remaining & dependencies[index])) ready |= bit;
        }
        if (!ready) return false;
        remaining &= ~ready;
    }
    return true;
}

bool signed_solution(
    const std::array<unsigned, 3>& sites, const std::vector<Gate>& gates,
    const std::vector<unsigned>& donors, const std::vector<Batch>& batches,
    const std::vector<SampledCircuit>& circuits, std::vector<unsigned>& roots,
    std::vector<unsigned>& dependencies, std::array<std::vector<Candidate>, 3>& rows
) {
    // A cut separates the live value from its original driver. The driver
    // still reads its original fanins with earlier repairs connected.
    for (unsigned index = 0; index < sites.size(); ++index) {
        dependencies[sites[index]] = 1U << index;
    }
    for (const Gate& gate : gates) {
        const unsigned parents = dependencies[gate.left] | dependencies[gate.right];
        roots[gate.out] = parents;
        if (gate.out != sites[0] && gate.out != sites[1] && gate.out != sites[2]) {
            dependencies[gate.out] = parents;
        }
    }
    for (unsigned tap = 0; tap < rows.size(); ++tap) {
        auto& row = rows[tap];
        row.clear();
        for (unsigned donor : donors) {
            const unsigned need = roots[donor];
            if (need & (1U << tap)) continue;
            for (bool inverted : {false, true}) {
                Candidate candidate {need, {}};
                bool valid = true;
                for (unsigned i = 0; i < batches.size(); ++i) {
                    const Mask difference = circuits[i].raw[donor] ^ batches[i].forced[tap];
                    const Mask matching = inverted ? difference : ~difference;
                    candidate.ok[i] = matching & circuits[i].accepted;
                    if (!covered(candidate.ok[i], batches[i].low)) {
                        valid = false;
                        break;
                    }
                }
                if (valid) row.push_back(candidate);
            }
        }
        if (row.empty()) return false;
    }

    for (const Candidate& a : rows[0]) {
        for (const Candidate& b : rows[1]) {
            if ((a.dependencies & 2) && (b.dependencies & 1)) continue;
            std::array<Mask, MAX_BATCHES> partial {};
            bool joint = true;
            for (unsigned i = 0; i < batches.size(); ++i) {
                partial[i] = a.ok[i] & b.ok[i];
                if (!covered(partial[i], batches[i].low)) {
                    joint = false;
                    break;
                }
            }
            if (!joint) continue;
            for (const Candidate& c : rows[2]) {
                bool valid = true;
                for (unsigned i = 0; i < batches.size(); ++i) {
                    if (!covered(partial[i] & c.ok[i], batches[i].low)) {
                        valid = false;
                        break;
                    }
                }
                if (valid && acyclic({a.dependencies, b.dependencies, c.dependencies})) {
                    return true;
                }
            }
        }
    }
    return false;
}

int main() {
    unsigned node_count, site_count, gate_count, input_count, output_count, batch_count;
    if (!(std::cin >> node_count >> site_count >> gate_count >> input_count >> output_count >> batch_count)) {
        return 1;
    }
    std::vector<unsigned> sites(site_count), inputs(input_count), outputs(output_count);
    std::vector<Gate> gates(gate_count);
    for (unsigned& bit : sites) std::cin >> bit;
    for (Gate& gate : gates) std::cin >> gate.type >> gate.out >> gate.left >> gate.right;
    for (unsigned& bit : inputs) std::cin >> bit;
    for (unsigned& bit : outputs) std::cin >> bit;

    std::vector<Batch> batches(batch_count);
    for (Batch& b : batches) {
        unsigned samples;
        if (!(std::cin >> samples) || samples < 1 || samples > 8) return 1;
        const Mask bytes = std::numeric_limits<Mask>::max() >> (8 * (8 - samples));
        b.mask = bytes;
        b.low = bytes & 0x0101010101010101ULL;
        b.forced = {b.low * 0xAA, b.low * 0xCC, b.low * 0xF0};
        b.inputs.resize(input_count);
        b.expected.resize(output_count);
        for (Mask& bits : b.inputs) std::cin >> bits;
        for (Mask& bits : b.expected) std::cin >> bits;
    }
    if (!std::cin || batch_count == 0 || batch_count > MAX_BATCHES) return 1;
    std::vector<SampledCircuit> circuits;
    for (unsigned index = 0; index < batch_count; ++index) {
        circuits.push_back({std::vector<Mask>(node_count), std::vector<Mask>(node_count), 0});
    }
    std::vector<unsigned> donors = sites;
    donors.push_back(0);
    std::vector<unsigned> roots(node_count), dependencies(node_count);
    std::array<std::vector<Candidate>, 3> rows;
    std::uint64_t tested = 0;
    std::uint64_t count = 0;
    std::uint64_t found = 0;
    for (unsigned i = 0; i < sites.size(); ++i) {
        for (unsigned j = i + 1; j < sites.size(); ++j) {
            for (unsigned k = j + 1; k < sites.size(); ++k) {
                const std::array<unsigned, 3> chosen = {sites[i], sites[j], sites[k]};
                ++tested;
                bool valid = true;
                for (unsigned index = 0; index < batches.size(); ++index) {
                    if (!evaluate(chosen, gates, inputs, outputs, batches[index], circuits[index])) {
                        valid = false;
                        break;
                    }
                }
                if (valid) {
                    ++count;
                    for (unsigned pi : inputs) dependencies[pi] = 0;
                    if (signed_solution(chosen, gates, donors, batches, circuits,
                                        roots, dependencies, rows)) {
                        ++found;
                    }
                }
            }
        }
    }
    std::cout << "{\"site_triples\":" << tested
              << ",\"triples_with_free_cut_values\":" << count
              << ",\"triples_with_acyclic_signed_donors\":" << found << "}\n";
}
