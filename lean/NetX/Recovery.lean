import Std.Sat.CNF
import Std.Tactic.BVDecide.LRAT

/-!
A pair of combinational AIGs with shared inputs and disjoint internal nodes.
The front end numbers the inputs 1..n and appends the two gate arrays.
Each literal is twice its node number plus an inversion bit. No external
clauses, solver status, or assumed cut equalities enter the checker.
-/
namespace NetX

open Std.Sat Std.Tactic.BVDecide

abbrev Pair := Nat × Nat
abbrev Valuation := Nat → Bool

structure Circuit where
  inputs : Nat
  gates : Array Pair
  outputs : List Pair

def bit (a : Valuation) (l : Nat) : Bool := a (l / 2) ^^ (l % 2 == 1)

def Circuit.gate? (g : Circuit) (i : Nat) :
    Option {p : Pair // p.1 / 2 < i ∧ p.2 / 2 < i} := do
  guard (g.inputs < i)
  let p ← g.gates[i - g.inputs - 1]?
  if h : p.1 / 2 < i ∧ p.2 / 2 < i then return ⟨p,h⟩ else none

def Circuit.node (g : Circuit) (x : Valuation) (i : Nat) : Bool :=
  match g.gate? i with
  | none => if i = 0 then false else x i
  | some ⟨(l,r),h⟩ =>
    (g.node x (l / 2) ^^ (l % 2 == 1)) && (g.node x (r / 2) ^^ (r % 2 == 1))
termination_by i
decreasing_by all_goals simp at h; omega

def Circuit.eval (g : Circuit) (side : Pair → Nat) (x : Valuation) : List Bool :=
  g.outputs.map fun p => bit (g.node x) (side p)

def Agree (a : Valuation) (ps : List Pair) : Prop :=
  ∀ p ∈ ps, bit a p.1 = bit a p.2

-- Even CNF variables refer to circuit nodes, odd variables to mismatch flags.
private def valuation (a flags : Valuation) (i : Nat) : Bool :=
  if i % 2 = 0 then a (i / 2) else flags (i / 2)

@[simp] private theorem even (a f : Valuation) (i : Nat) :
    valuation a f (2*i) = a i := by
  simp [valuation, show 2*i % 2 = 0 by omega, show 2*i / 2 = i by omega]

@[simp] private theorem odd (a f : Valuation) (i : Nat) :
    valuation a f (2*i+1) = f i := by
  simp [valuation, show (2*i+1) % 2 = 1 by omega, show (2*i+1) / 2 = i by omega]

private def lit (l : Nat) (pos : Bool) : Literal Nat :=
  (2 * (l / 2), pos ^^ (l % 2 == 1))

private def clause (ls : List (Literal Nat)) : CNF.Clause Nat := .ofLiterals ls

private theorem lit_eval (a f : Valuation) (l : Nat) (b : Bool) :
    (valuation a f (lit l b).1 == (lit l b).2) = (bit a l == b) := by
  simp only [lit, even, bit]
  cases a (l / 2) <;> cases (l % 2 == 1) <;> cases b <;> decide

private def gateCNF (g : Circuit) (i : Nat) : CNF Nat :=
  match g.gate? i with
  | none => .empty
  | some ⟨(l,r),_⟩ =>
    CNF.empty
      |>.add (clause [(2*i, false), lit l true])
      |>.add (clause [(2*i, false), lit r true])
      |>.add (clause [(2*i, true), lit l false, lit r false])

private theorem gate_sat (g : Circuit) (x f : Valuation) (i : Nat) :
    (gateCNF g i).eval (valuation (g.node x) f) = true := by
  unfold gateCNF
  split
  · simp
  next l r h hg =>
    have hn : g.node x i = (bit (g.node x) l && bit (g.node x) r) := by
      rw [Circuit.node, hg]
      rfl
    simp only [CNF.eval_add, CNF.eval_empty, clause, CNF.Clause.eval,
      CNF.Clause.literals_ofLiterals, List.any_cons, List.any_nil, lit_eval, even, hn]
    cases bit (g.node x) l <;> cases bit (g.node x) r <;> decide

private def conjoin {α : Type} (xs : List α) (encode : α → CNF Nat) : CNF Nat :=
  xs.foldl (fun acc x => acc ++ encode x) .empty

private theorem conjoin_sat {α : Type} {xs : List α} {encode : α → CNF Nat} {a : Valuation}
    (h : ∀ x ∈ xs, (encode x).eval a = true) : (conjoin xs encode).eval a = true := by
  suffices ∀ init : CNF Nat, init.eval a = true →
      (xs.foldl (fun acc x => acc ++ encode x) init).eval a = true from this .empty (by simp)
  induction xs with
  | nil => simp
  | cons x xs ih =>
    intro init hi
    simp only [List.foldl_cons]
    exact ih (fun y hy => h y (by simp [hy])) _ (by simp [hi, h x (by simp)])

def baseCNF (g : Circuit) : CNF Nat :=
  (conjoin (List.range (g.inputs + g.gates.size + 1)) (gateCNF g)).add (clause [(0,false)])

private theorem base_sat (g : Circuit) (x f : Valuation) :
    (baseCNF g).eval (valuation (g.node x) f) = true := by
  have h0 : g.node x 0 = false := by rw [Circuit.node]; simp [Circuit.gate?, guard]
  simp only [baseCNF, CNF.eval_add, Bool.and_eq_true]
  exact ⟨by simp [clause, CNF.Clause.eval, valuation, h0],
    conjoin_sat (fun i _ => gate_sat g x f i)⟩

private def equalCNF (p : Pair) : CNF Nat :=
  CNF.empty
    |>.add (clause [lit p.1 true, lit p.2 false])
    |>.add (clause [lit p.1 false, lit p.2 true])

private def diffCNF (p : Pair × Nat) : CNF Nat :=
  let d := 2*p.2 + 1
  let (l,r) := p.1
  CNF.empty
    |>.add (clause [(d,false), lit l false, lit r false])
    |>.add (clause [(d,false), lit l true, lit r true])
    |>.add (clause [(d,true), lit l false, lit r true])
    |>.add (clause [(d,true), lit l true, lit r false])

abbrev Guard := List (Nat × Bool)

structure Query where
  facts : List Pair
  path : Guard
  targets : List Pair

def Query.cnf (q : Query) (base : CNF Nat) : CNF Nat :=
  let ds := q.targets.zipIdx
  (base ++ conjoin q.facts equalCNF ++
    conjoin q.path (fun (i,b) => CNF.empty.add (clause [(2*i,b)])) ++ conjoin ds diffCNF).add
      (clause (ds.map fun p => (2*p.2+1, true)))

theorem Query.sound (g : Circuit) (q : Query) (x : Valuation)
    (hf : Agree (g.node x) q.facts) (hp : ∀ p ∈ q.path, g.node x p.1 = p.2)
    (h : (q.cnf (baseCNF g)).Unsat) : Agree (g.node x) q.targets := by
  let a := g.node x
  let f := fun (i : Nat) => match q.targets[i]? with
    | some (l,r) => bit a l ^^ bit a r
    | none => false
  intro p hm
  obtain ⟨i, hi⟩ := List.mem_iff_getElem?.mp hm
  apply Classical.byContradiction
  intro ne
  have diff : f i = true := by simp [f, hi, a, ne]
  have sat : (q.cnf (baseCNF g)).eval (valuation a f) = true := by
    simp only [cnf, CNF.eval_add, CNF.eval_append, Bool.and_eq_true]
    refine ⟨?_, ⟨⟨⟨base_sat g x f, conjoin_sat ?_⟩, conjoin_sat ?_⟩, conjoin_sat ?_⟩⟩
    · simp only [clause, CNF.Clause.eval, CNF.Clause.literals_ofLiterals, List.any_eq_true]
      exact ⟨(2*i+1, true), List.mem_map.mpr ⟨(p,i), List.mem_zipIdx_iff_getElem?.mpr hi, rfl⟩,
        by simp [diff]⟩
    · intro u hu
      have he : bit a u.1 = bit a u.2 := hf u hu
      simp only [equalCNF, CNF.eval_add, CNF.eval_empty, clause, CNF.Clause.eval,
        CNF.Clause.literals_ofLiterals, List.any_cons, List.any_nil, lit_eval, he]
      cases bit a u.2 <;> decide
    · rintro ⟨j,b⟩ hj
      have he : a j = b := hp _ hj
      simp [clause, CNF.Clause.eval, he]
    · rintro ⟨⟨l,r⟩,j⟩ hj
      have he : q.targets[j]? = some (l,r) := List.mem_zipIdx_iff_getElem?.mp hj
      have flag : f j = (bit a l ^^ bit a r) := by simp [f, he]
      simp only [diffCNF, CNF.eval_add, CNF.eval_empty, clause, CNF.Clause.eval,
        CNF.Clause.literals_ofLiterals, List.any_cons, List.any_nil, lit_eval, odd, flag]
      cases bit a l <;> cases bit a r <;> decide
  exact Bool.noConfusion (sat.symm.trans (h _))

structure Step where
  targets : List Pair
  controls : List Nat

def paths : List Nat → List Guard
  | [] => [[]]
  | i :: is => (paths is).flatMap fun rest => [(i,false) :: rest, (i,true) :: rest]

private theorem covered (a : Valuation) (is : List Nat) :
    ∃ path ∈ paths is, ∀ p ∈ path, a p.1 = p.2 := by
  induction is with
  | nil => exact ⟨[], by simp [paths], by simp⟩
  | cons i is ih =>
    obtain ⟨rest, hm, h⟩ := ih
    refine ⟨(i, a i) :: rest, ?_, ?_⟩
    · apply List.mem_flatMap.mpr
      exact ⟨rest, hm, by cases a i <;> simp⟩
    · exact List.forall_mem_cons.mpr ⟨rfl, h⟩

-- The certificate selects targets, never the assumptions of a query.
def queries : List Step → List Pair → List Query
  | [], _ => []
  | step :: steps, facts =>
    ((paths step.controls).map fun path => ⟨facts, path, step.targets⟩) ++
    queries steps (step.targets ++ facts)

private theorem compose (g : Circuit) (x : Valuation) (steps : List Step)
    (facts : List Pair) (known : Agree (g.node x) facts)
    (checked : ∀ q ∈ queries steps facts, (q.cnf (baseCNF g)).Unsat) :
    Agree (g.node x) (steps.flatMap Step.targets) := by
  induction steps generalizing facts with
  | nil => simp [Agree]
  | cons s ss ih =>
    obtain ⟨path, hm, hp⟩ := covered (g.node x) s.controls
    have here : Agree (g.node x) s.targets :=
      Query.sound g ⟨facts,path,s.targets⟩ x known hp
        (checked _ (List.mem_append_left _ (List.mem_map.mpr ⟨path,hm,rfl⟩)))
    have rest := ih (s.targets ++ facts)
      (fun p h => (List.mem_append.mp h).elim (here p) (known p))
      (fun q h => checked q (List.mem_append_right _ h))
    exact fun p h => (List.mem_append.mp h).elim (here p) (rest p)

private def replay (base : CNF Nat) : List Query → List ByteArray → Bool
  | [], [] => true
  | q :: qs, proof :: proofs =>
    match LRAT.parseLRATProof proof with
    | .ok actions => LRAT.check actions (q.cnf base) && replay base qs proofs
    | .error _ => false
  | _, _ => false

private theorem replay_sound (base : CNF Nat) (qs : List Query) (proofs : List ByteArray)
    (h : replay base qs proofs) : ∀ q ∈ qs, (q.cnf base).Unsat := by
  induction qs generalizing proofs with
  | nil => simp
  | cons q qs ih =>
    cases proofs with
    | nil => simp [replay] at h
    | cons pr prs =>
      rw [replay] at h
      split at h
      next actions _ =>
        simp only [Bool.and_eq_true] at h
        obtain ⟨head, tail⟩ := h
        exact List.forall_mem_cons.mpr ⟨LRAT.check_sound _ _ head, ih prs tail⟩
      next => contradiction

def Circuit.valid (g : Circuit) : Bool :=
  !g.outputs.isEmpty &&
  (List.range g.gates.size).all (fun i => (g.gate? (g.inputs + 1 + i)).isSome) &&
  g.outputs.all (fun p => p.1 / 2 ≤ g.inputs + g.gates.size && p.2 / 2 ≤ g.inputs + g.gates.size)

def checkSteps (g : Circuit) (steps : List Step) (proofs : List ByteArray) : Bool :=
  replay (baseCNF g) (queries steps []) proofs

theorem checkSteps_sound (g : Circuit) (steps : List Step) (proofs : List ByteArray)
    (h : checkSteps g steps proofs) (x : Valuation) :
    Agree (g.node x) (steps.flatMap Step.targets) :=
  compose g x steps [] (by simp [Agree]) (replay_sound _ _ _ h)

def checkRecovery (g : Circuit) (steps : List Step) (proofs : List ByteArray) : Bool :=
  let claims := steps.flatMap Step.targets
  g.valid && g.outputs.all claims.contains && checkSteps g steps proofs

theorem checkRecovery_sound (g : Circuit) (steps : List Step) (proofs : List ByteArray)
    (h : checkRecovery g steps proofs) :
    ∀ x, g.eval Prod.fst x = g.eval Prod.snd x := by
  simp only [checkRecovery, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem] at h
  intro x
  have proved := checkSteps_sound g steps proofs h.2 x
  exact List.map_congr_left (fun p hp => proved p (h.1.2 p hp))

end NetX
