#include <algorithm>
#include <array>
#include <cstdint>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

using Word = std::uint64_t;
#ifndef NETX_ECO_CUTS
#define NETX_ECO_CUTS 3
#endif

constexpr unsigned cut_count = NETX_ECO_CUTS;
static_assert(cut_count == 3 || cut_count == 4);
constexpr unsigned states_per_input = 1U << cut_count;
constexpr unsigned inputs_per_batch = 64 / states_per_input;
constexpr unsigned max_batches = 32;

struct Gate {
    unsigned kind, out, left, right, negated;
};

struct Batch {
    Word mask, low;
    std::array<Word, cut_count> forced;
    std::vector<Word> inputs, outputs;
};

struct Circuit {
    std::vector<Word> raw, rails;
    Word accepted;
};

struct Candidate {
    unsigned donor, needs;
    bool negated;
    std::array<Word, max_batches> matching;
};

using Choice = std::array<unsigned, cut_count>;

bool covered(Word values, Word low) {
    if constexpr (cut_count == 4) values |= values >> 8;
    values |= values >> 4;
    values |= values >> 2;
    values |= values >> 1;
    return (values & low) == low;
}

bool acyclic(const std::array<const Candidate*, cut_count>& program) {
    unsigned unresolved = (1U << cut_count) - 1;
    while (unresolved) {
        unsigned ready = 0;
        for (unsigned tap = 0; tap < cut_count; ++tap) {
            const unsigned bit = 1U << tap;
            if ((unresolved & bit) && !(unresolved & program[tap]->needs)) {
                ready |= bit;
            }
        }
        if (!ready) return false;
        unresolved ^= ready;
    }
    return true;
}

struct Search {
    unsigned node_count;
    std::array<unsigned, 2> anchors;
    std::vector<unsigned> sites, inputs, outputs, donor_bits;
    std::vector<Gate> gates;
    std::vector<Batch> batches;
    std::vector<Circuit> states;
    std::vector<unsigned> cuts, dependencies, old_dependencies;
    std::array<std::vector<Candidate>, cut_count> choices;
    std::vector<Word> reachable;
    Word required = 0;
    std::uint64_t tested = 0, cone_survivors = 0, free_survivors = 0, signed_survivors = 0;
    Choice active {};
    std::array<unsigned, cut_count> result_donors {};
    std::array<bool, cut_count> result_negated {};

    static void assign(std::vector<Word>& rails, unsigned bit, Word value) {
        rails[bit * 2] = value;
        rails[bit * 2 + 1] = ~value;
    }

    explicit Search(std::istream& in) {
        unsigned site_count, gate_count, input_count, output_count, batch_count;
        if (!(in >> node_count >> site_count >> gate_count >> input_count >> output_count
                 >> batch_count)
                || batch_count == 0 || batch_count > max_batches || output_count >= 64) {
            throw std::runtime_error("invalid input header");
        }
        anchors = {0, 1};
        if constexpr (cut_count == 4) in >> anchors[0] >> anchors[1];
        sites.resize(site_count);
        gates.resize(gate_count);
        inputs.resize(input_count);
        outputs.resize(output_count);
        batches.resize(batch_count);
        for (unsigned& bit : sites) in >> bit;
        for (Gate& g : gates) {
            in >> g.kind >> g.out >> g.left >> g.right;
            if constexpr (cut_count == 4) {
                in >> g.negated;
            } else {
                // The original three-cut receipt lists unsigned operands.
                g.left *= 2;
                g.right *= 2;
                if (g.kind == 1) {
                    g.left ^= 1;
                    g.kind = 0;
                }
            }
        }
        for (unsigned& bit : inputs) in >> bit;
        for (unsigned& bit : outputs) in >> bit;
        for (Batch& b : batches) {
            unsigned samples = 0;
            if (!(in >> samples) || samples == 0 || samples > inputs_per_batch) {
                throw std::runtime_error("invalid sample batch");
            }
            b.mask = std::numeric_limits<Word>::max() >> (states_per_input * (inputs_per_batch - samples));
            b.low = 0;
            for (unsigned i = 0; i < samples; ++i) b.low |= Word(1) << (states_per_input * i);
            for (unsigned tap = 0; tap < cut_count; ++tap) {
                Word pattern = 0;
                for (unsigned value = 0; value < states_per_input; ++value) {
                    if (value & (1U << tap)) pattern |= Word(1) << value;
                }
                b.forced[tap] = b.low * pattern;
            }
            b.inputs.resize(input_count);
            b.outputs.resize(output_count);
            for (Word& value : b.inputs) in >> value;
            for (Word& value : b.outputs) in >> value;
            states.push_back({std::vector<Word>(node_count), std::vector<Word>(2 * node_count), 0});
        }
        if (!in) throw std::runtime_error("truncated circuit input");
        donor_bits = sites;
        donor_bits.insert(donor_bits.begin(), 0);
        cuts.resize(node_count);
        dependencies.resize(node_count);
        old_dependencies.resize(node_count);
        reachable.resize(node_count);
        for (unsigned index = 0; index < batches.size(); ++index) {
            evaluate(index, false);
            for (unsigned i = 0; i < outputs.size(); ++i) {
                if ((states[index].rails[2 * outputs[i]] ^ batches[index].outputs[i]) & batches[index].mask) {
                    const Word bit = Word(1) << i;
                    reachable[outputs[i]] |= bit;
                    required |= bit;
                }
            }
        }
        for (auto it = gates.rbegin(); it != gates.rend(); ++it) {
            reachable[it->left >> 1] |= reachable[it->out];
            if (it->kind != 0) reachable[it->right >> 1] |= reachable[it->out];
        }
    }

    bool evaluate(unsigned index, bool repair) {
        const Batch& batch = batches[index];
        Circuit& c = states[index];
        assign(c.rails, 0, 0);
        assign(c.rails, 1, ~Word(0));
        c.raw[0] = 0;
        c.raw[1] = ~Word(0);
        for (unsigned i = 0; i < inputs.size(); ++i) {
            assign(c.rails, inputs[i], batch.inputs[i]);
            c.raw[inputs[i]] = batch.inputs[i];
        }
        if (repair) {
            for (unsigned i = 0; i < cut_count; ++i) {
                assign(c.rails, active[i], batch.forced[i]);
            }
        }
        for (const Gate& g : gates) {
            const Word a = c.rails[g.left];
            const Word b = c.rails[g.right];
            Word value;
            switch (g.kind) {
                case 0: value = a; break;
                case 2: value = a & b; break;
                case 3: value = a | b; break;
                case 4: value = a ^ b; break;
                case 5: value = ~(a ^ b); break;
                default: throw std::runtime_error("unrecognized gate");
            }
            if (g.negated) value = ~value;
            c.raw[g.out] = value;
            if (!cuts[g.out]) assign(c.rails, g.out, value);
        }
        Word accepted = batch.mask;
        for (unsigned i = 0; i < outputs.size(); ++i) {
            accepted &= ~(c.rails[2 * outputs[i]] ^ batch.outputs[i]);
        }
        c.accepted = accepted;
        return covered(accepted, batch.low);
    }

    bool find_choices() {
        // A cut's original driver sees revised fanin values. Its old value
        // depends on earlier cuts consumed by that driver.
        for (unsigned pi : inputs) dependencies[pi] = cuts[pi];
        for (const Gate& g : gates) {
            unsigned need = dependencies[g.left >> 1];
            if (g.kind != 0) need |= dependencies[g.right >> 1];
            old_dependencies[g.out] = need;
            dependencies[g.out] = cuts[g.out] ? cuts[g.out] : need;
        }

        for (unsigned tap = 0; tap < cut_count; ++tap) {
            auto& row = choices[tap];
            row.clear();
            for (unsigned donor : donor_bits) {
                const unsigned need = old_dependencies[donor];
                if (need & (1U << tap)) continue;
                for (bool negated : {false, true}) {
                    Candidate candidate {};
                    candidate.donor = donor;
                    candidate.needs = need;
                    candidate.negated = negated;
                    bool valid = true;
                    for (unsigned i = 0; i < batches.size(); ++i) {
                        const Word raw = states[i].raw[donor];
                        const Word needed = batches[i].forced[tap];
                        const Word agreement = negated ? raw ^ needed : ~(raw ^ needed);
                        const Word hits = agreement & states[i].accepted;
                        candidate.matching[i] = hits;
                        if (!covered(hits, batches[i].low)) {
                            valid = false;
                            break;
                        }
                    }
                    if (valid) row.push_back(candidate);
                }
            }
            if (row.empty()) return false;
        }
        return true;
    }

    bool three_site_choices() {
        // A three-site patch can use one separate imported value per site.
        static_assert(cut_count >= 3);
        std::array<const Candidate*, cut_count> program {};
        for (const Candidate& first : choices[0]) {
            program[0] = &first;
            for (const Candidate& second : choices[1]) {
                program[1] = &second;
                std::array<Word, max_batches> pair;
                if (!intersect(first.matching, second.matching, pair)) continue;
                for (const Candidate& third : choices[2]) {
                    program[2] = &third;
                    std::array<Word, max_batches> joint;
                    if (intersect(pair, third.matching, joint) && acyclic(program)) {
                        return true;
                    }
                }
            }
        }
        return false;
    }

    bool same_root_pair(unsigned first, unsigned second) {
        // The four rectification points have only three imported values.
        // At least one pair of sites must share the old driver.
        const std::vector<Candidate>& row = choices[second];
        unsigned cursor = 0;
        std::array<unsigned, 2> others {};
        unsigned other_count = 0;
        for (unsigned tap = 0; tap < cut_count; ++tap) {
            if (tap != first && tap != second) others[other_count++] = tap;
        }
        std::array<const Candidate*, cut_count> program {};
        for (const Candidate& left : choices[first]) {
            while (cursor < row.size() && row[cursor].donor < left.donor) ++cursor;
            program[first] = &left;
            for (unsigned j = cursor; j < row.size() && row[j].donor == left.donor; ++j) {
                const Candidate& right = row[j];
                program[second] = &right;
                std::array<Word, max_batches> pair;
                if (!intersect(left.matching, right.matching, pair)) continue;
                for (const Candidate& third : choices[others[0]]) {
                    program[others[0]] = &third;
                    std::array<Word, max_batches> partial;
                    if (!intersect(pair, third.matching, partial)) continue;
                    for (const Candidate& fourth : choices[others[1]]) {
                        program[others[1]] = &fourth;
                        std::array<Word, max_batches> joint;
                        if (intersect(partial, fourth.matching, joint) && acyclic(program)) {
                            for (unsigned tap = 0; tap < cut_count; ++tap) {
                                result_donors[tap] = program[tap]->donor;
                                result_negated[tap] = program[tap]->negated;
                            }
                            return true;
                        }
                    }
                }
            }
        }
        return false;
    }

    bool intersect(const std::array<Word, max_batches>& a, const std::array<Word, max_batches>& b,
                   std::array<Word, max_batches>& result) const {
        for (unsigned i = 0; i < batches.size(); ++i) {
            result[i] = a[i] & b[i];
            if (!covered(result[i], batches[i].low)) return false;
        }
        return true;
    }

    void check() {
        ++tested;
        Word hit = 0;
        for (unsigned site : active) hit |= reachable[site];
        if (hit != required) return;
        ++cone_survivors;
        for (unsigned i = 0; i < cut_count; ++i) cuts[active[i]] = 1U << i;
        bool valid = true;
        for (unsigned index = 0; index < batches.size(); ++index) {
            if (!evaluate(index, true)) {
                valid = false;
                break;
            }
        }
        if (valid) {
            ++free_survivors;
            if (find_choices()) {
                if constexpr (cut_count == 3) {
                    signed_survivors += three_site_choices();
                } else {
                    for (unsigned i = 0; i < cut_count; ++i) {
                        for (unsigned j = i + 1; j < cut_count; ++j) {
                            if (same_root_pair(i, j)) {
                                emit_candidate();
                                for (unsigned site : active) cuts[site] = 0;
                                return;
                            }
                        }
                    }
                }
            }
        }
        for (unsigned site : active) cuts[site] = 0;
    }

    void emit_candidate() {
        ++signed_survivors;
        if (signed_survivors > 192) return;
        std::cout << "{\"sites\":[";
        for (unsigned i = 0; i < cut_count; ++i) {
            if (i) std::cout << ',';
            std::cout << active[i];
        }
        std::cout << "],\"donors\":[";
        for (unsigned i = 0; i < cut_count; ++i) {
            if (i) std::cout << ',';
            std::cout << '[' << result_donors[i] << ',' << result_negated[i] << ']';
        }
        std::cout << "]}\n";
    }

    void enumerate(const std::string& region, unsigned first, unsigned end) {
        if (region.size() != anchors.size()) throw std::runtime_error("invalid anchor region");
        std::vector<unsigned> variable;
        unsigned fixed = 0;
        for (unsigned bit : sites) {
            const auto index = std::find(anchors.begin(), anchors.end(), bit) - anchors.begin();
            const char state = index == 2 ? 'x' : region[index];
            if (state == 'x') {
                variable.push_back(bit);
            } else if (state == '1') {
                active[fixed++] = bit;
            } else if (state != '0') {
                throw std::runtime_error("invalid anchor state");
            }
        }
        const unsigned n = variable.size();
        end = std::min(end, n);
        for (unsigned i = first; i < end && i + cut_count - fixed <= n; ++i) {
            active[fixed] = variable[i];
            trailing(variable, fixed + 1, i + 1);
        }
        if constexpr (cut_count == 3) {
            std::cout << "{\"site_triples\":" << tested
                      << ",\"triples_with_free_cut_values\":" << free_survivors
                      << ",\"triples_with_acyclic_signed_donors\":" << signed_survivors
                      << "}\n";
        } else {
            std::cout << "{\"region\":\"" << region << "\",\"first\":" << first
                      << ",\"end\":" << end << ",\"tested\":" << tested
                      << ",\"cone_survivors\":" << cone_survivors
                      << ",\"free_survivors\":" << free_survivors
                      << ",\"signed_survivors\":" << signed_survivors << "}\n";
        }
    }

    void trailing(const std::vector<unsigned>& variable, unsigned slot, unsigned from) {
        if (slot == cut_count) {
            check();
            return;
        }
        for (unsigned i = from; i + cut_count - slot <= variable.size(); ++i) {
            active[slot] = variable[i];
            trailing(variable, slot + 1, i + 1);
        }
    }
};


int main(int argc, char** argv) {
    if constexpr (cut_count == 3) {
        if (argc != 1) return 1;
        Search search(std::cin);
        search.enumerate("xx", 0, search.sites.size());
    } else {
        if (argc != 4) return 1;
        Search search(std::cin);
        search.enumerate(argv[1], std::stoul(argv[2]), std::stoul(argv[3]));
    }
}
