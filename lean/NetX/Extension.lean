import NetX.Algebra

namespace NetX

def Circuit.extend (g : Circuit) (extra : Array Pair) : Circuit :=
  { g with gates := g.gates ++ extra }

private theorem gate_extend (g : Circuit) (extra : Array Pair) (i : Nat)
    (hi : i ≤ g.inputs + g.gates.size) :
    (g.extend extra).gate? i = g.gate? i := by
  by_cases h : g.inputs < i
  · have bound : i - g.inputs - 1 < g.gates.size := by omega
    simp [Circuit.gate?, Circuit.extend, Array.getElem?_append_left bound]
    rfl
  · simp [Circuit.gate?, Circuit.extend, guard, h]
    rfl

private theorem node_extend (g : Circuit) (extra : Array Pair) (x : Valuation) (i : Nat)
    (hi : i ≤ g.inputs + g.gates.size) :
    (g.extend extra).node x i = g.node x i := by
  induction i using Nat.strongRecOn with
  | ind i ih =>
    conv => rhs; rw [Circuit.node]
    conv => lhs; rw [Circuit.node, gate_extend g extra i hi]
    split
    · rfl
    next l r h _ =>
      simp only at h
      rw [ih (l/2) h.1 (by omega), ih (r/2) h.2 (by omega)]

private theorem eval_extend (g : Circuit) (extra : Array Pair) (x : Valuation)
    (hg : g.valid) (side : Pair → Nat) (hs : side = Prod.fst ∨ side = Prod.snd) :
    (g.extend extra).eval side x = g.eval side x := by
  simp only [Circuit.valid, Bool.and_eq_true, List.all_eq_true, decide_eq_true_eq] at hg
  apply List.map_congr_left
  intro p hp
  have bound : side p / 2 ≤ g.inputs + g.gates.size := by
    rcases hs with rfl | rfl
    · exact (hg.2 p hp).1
    · exact (hg.2 p hp).2
  simp only [bit, node_extend g extra x _ bound]

def checkCombined (g : Circuit) (extra : Array Pair) (steps : List Step)
    (proofs : List ByteArray) (ms : List Algebra.Multiple) : Bool :=
  g.valid && Algebra.check (g.extend extra) steps proofs ms

theorem checkCombined_sound (g : Circuit) (extra : Array Pair) (steps : List Step)
    (proofs : List ByteArray) (ms : List Algebra.Multiple)
    (h : checkCombined g extra steps proofs ms) :
    ∀ x, g.eval Prod.fst x = g.eval Prod.snd x := by
  intro x
  simp only [checkCombined, Bool.and_eq_true] at h
  rw [← eval_extend g extra x h.1 _ (.inl rfl), ← eval_extend g extra x h.1 _ (.inr rfl)]
  exact Algebra.check_sound _ _ _ _ h.2 x

end NetX
