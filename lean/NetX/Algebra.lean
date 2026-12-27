import NetX.Recovery

/-!
A Boolean polynomial certificate is a list of monomial multiples of gate
equations. Lean reconstructs the weighted output difference. Vanishing of
every coefficient modulo 2^width implies equality of the entire bit vector.
-/
namespace NetX.Algebra

abbrev Term := List Nat × Int
abbrev Multiple := Nat × Term

private def val (b : Bool) : Int := if b then 1 else 0

private def mon (a : Valuation) (m : List Nat) : Int := val (m.all a)

private def eval (a : Valuation) (ts : List Term) : Int :=
  (ts.map fun (m,c) => c * mon a m).sum

@[simp] private theorem eval_append (a : Valuation) (s t : List Term) :
    eval a (s ++ t) = eval a s + eval a t := by simp [eval]

@[simp] private theorem eval_cons (a : Valuation) (m : List Nat) (c : Int) (t : List Term) :
    eval a ((m,c) :: t) = c * mon a m + eval a t := by simp [eval]

@[simp] private theorem eval_nil (a : Valuation) : eval a [] = 0 := by simp [eval]

private def term (m : List Nat) (c : Int) : Term :=
  ((m.mergeSort (· ≤ ·)).eraseDups, c)

private theorem eval_term (a : Valuation) (m : List Nat) (c : Int) :
    eval a [term m c] = c * mon a m := by
  have eq : ((m.mergeSort (· ≤ ·)).eraseDups.all a) = m.all a := by
    apply Bool.eq_iff_iff.mpr
    simp only [List.all_eq_true, List.mem_eraseDups, List.mem_mergeSort]
  simp [term, mon, eq]

private def literal (l : Nat) (m : List Nat) (c : Int) : List Term :=
  if l % 2 == 1 then [term m c] ++ [term (l/2 :: m) (-c)] else [term (l/2 :: m) c]

private theorem eval_lit (a : Valuation) (l : Nat) (m : List Nat) (c : Int) :
    eval a (literal l m c) = if bit a l then c * mon a m else 0 := by
  unfold literal
  split <;> rename_i h <;> simp only [eval_append, eval_term, mon, List.all_cons, bit]
  all_goals by_cases ha : a (l / 2) = true <;> simp_all [Int.neg_mul, val] <;> omega

private def product (l r : Nat) (m : List Nat) (c : Int) : List Term :=
  if l % 2 == 1 then literal r m c ++ literal r (l/2 :: m) (-c)
  else literal r (l/2 :: m) c

private theorem eval_prod (a : Valuation) (l r : Nat) (m : List Nat) (c : Int) :
    eval a (product l r m c) = if bit a l && bit a r then c * mon a m else 0 := by
  unfold product
  split <;> rename_i h <;> simp only [eval_append, eval_lit, mon, List.all_cons]
  all_goals cases bit a r <;> by_cases ha : a (l / 2) = true <;> simp_all [bit, Int.neg_mul, val] <;> omega

private def gateMultiple (g : Circuit) (p : Multiple) : List Term :=
  let (i, m, c) := p
  if i = 0 then [term (0 :: m) (-c)] else
  match g.gate? i with
  | none => []
  | some ⟨(l,r),_⟩ => product l r m c ++ [term (i :: m) (-c)]

private theorem gate_zero (g : Circuit) (x : Valuation) (p : Multiple) :
    eval (g.node x) (gateMultiple g p) = 0 := by
  obtain ⟨i,m,c⟩ := p
  simp only [gateMultiple]
  split
  · have h0 : g.node x 0 = false := by rw [Circuit.node]; simp [Circuit.gate?, guard]
    rw [eval_term]
    simp [mon, h0, val]
  split
  · simp
  next l r h hg =>
    have hn : g.node x i = (bit (g.node x) l && bit (g.node x) r) := by
      rw [Circuit.node, hg]
      rfl
    simp only [eval_append, eval_prod, eval_term, mon, List.all_cons, hn]
    cases bit (g.node x) l <;> cases bit (g.node x) r <;> simp [val, Int.neg_mul] <;> omega

-- Even references name gates. Odd references name previously checked equalities.
private def multiple (g : Circuit) (facts : Array Pair) (p : Multiple) : List Term :=
  let (ref, m, c) := p
  if ref % 2 == 0 then gateMultiple g (ref / 2, m, c)
  else match facts[ref / 2]? with
    | none => []
    | some (l,r) => literal r m c ++ literal l m (-c)

private theorem multiple_zero (g : Circuit) (x : Valuation) (facts : List Pair)
    (hf : Agree (g.node x) facts) (p : Multiple) :
    eval (g.node x) (multiple g facts.toArray p) = 0 := by
  obtain ⟨ref,m,c⟩ := p
  simp only [multiple, List.getElem?_toArray]
  split
  · exact gate_zero g x _
  split
  · simp
  next l r he =>
    have eq := hf (l,r) (List.mem_iff_getElem?.mpr ⟨_,he⟩)
    simp only [eval_append, eval_lit, eq]
    cases bit (g.node x) r <;> simp [Int.neg_mul] <;> omega

private def word : List Bool → Int
  | [] => 0
  | b :: bs => val b + 2 * word bs

private theorem bounds (bs : List Bool) : 0 ≤ word bs ∧ word bs < 2 ^ bs.length := by
  induction bs with
  | nil => simp [word]
  | cons b bs ih =>
    simp only [word, List.length_cons, Int.pow_succ]
    cases b <;> simp [val] <;> omega

private theorem unique (s t : List Bool) (len : s.length = t.length)
    (h : word s = word t) : s = t := by
  induction s generalizing t with
  | nil => cases t <;> simp_all
  | cons a s ih =>
    cases t with
    | nil => simp at len
    | cons b t =>
      have ht : s.length = t.length := by simpa using len
      cases a <;> cases b <;> simp [word, val] at h ⊢ <;> first | omega | exact ih t ht (by omega)

private def goal : List Pair → Int → List Term
  | [], _ => []
  | (l,r) :: ps, c => literal l [] c ++ literal r [] (-c) ++ goal ps (2*c)

private theorem eval_goal (a : Valuation) (ps : List Pair) (c : Int) :
    eval a (goal ps c) =
      c * (word (ps.map (fun p => bit a p.1)) - word (ps.map (fun p => bit a p.2))) := by
  induction ps generalizing c with
  | nil => simp [goal, word]
  | cons p ps ih =>
    obtain ⟨l,r⟩ := p
    simp only [goal, eval_append, eval_lit, ih, List.map_cons, word]
    cases bit a l <;> cases bit a r <;> simp [mon, val] <;> grind

private def cancel (d : Int) : List Term → List Nat → Int → Bool
  | [], _, c => c % d == 0
  | (n,b) :: ts, m, c =>
    if m == n then cancel d ts n (c+b)
    else c % d == 0 && cancel d ts n b

private theorem cancel_sound (d : Int) (a : Valuation) (ts : List Term) (m : List Nat) (c : Int)
    (h : cancel d ts m c) : d ∣ c * mon a m + eval a ts := by
  induction ts generalizing m c with
  | nil =>
    simp [cancel] at h
    simpa using Int.dvd_mul_of_dvd_left (c := mon a m) (Int.dvd_iff_emod_eq_zero.mpr h)
  | cons p ts ih =>
    obtain ⟨n,b⟩ := p
    rw [cancel] at h
    split at h
    next he =>
      simp only [beq_iff_eq] at he
      subst m
      simpa [Int.add_mul, Int.add_assoc] using ih n (c+b) h
    next =>
      simp [Bool.and_eq_true] at h
      rw [eval_cons]
      exact Int.dvd_add (Int.dvd_mul_of_dvd_left (Int.dvd_iff_emod_eq_zero.mpr h.1)) (ih n b h.2)

private theorem perm_eval (a : Valuation) (s t : List Term) (h : s.Perm t) :
    eval a s = eval a t := by
  induction h with
  | nil => rfl
  | cons x _ ih => obtain ⟨m,c⟩ := x; simp [ih]
  | swap x y _ => obtain ⟨m,c⟩ := x; obtain ⟨n,b⟩ := y; simp; omega
  | trans _ _ ih1 ih2 => exact ih1.trans ih2

def check (g : Circuit) (steps : List Step) (proofs : List ByteArray)
    (ms : List Multiple) : Bool :=
  let facts := (steps.flatMap Step.targets).toArray
  let ts := goal g.outputs 1 ++ ms.flatMap (multiple g facts)
  g.valid && checkSteps g steps proofs && cancel (2 ^ g.outputs.length) (ts.mergeSort fun x y => !(y.1.lex x.1)) [] 0

theorem check_sound (g : Circuit) (steps : List Step) (proofs : List ByteArray)
    (ms : List Multiple) (h : check g steps proofs ms) :
    ∀ x, g.eval Prod.fst x = g.eval Prod.snd x := by
  intro x
  simp only [check, Bool.and_eq_true] at h
  have hf := checkSteps_sound g steps proofs h.1.2 x
  let facts := (steps.flatMap Step.targets).toArray
  let a := g.node x
  let ts := goal g.outputs 1 ++ ms.flatMap (multiple g facts)
  have hz : eval a (ms.flatMap (multiple g facts)) = 0 := by
    clear h ts
    induction ms with
    | nil => simp
    | cons p ps ih => simp only [List.flatMap_cons, eval_append, ih, Int.add_zero]; exact multiple_zero g x _ hf p
  have hd : 2 ^ g.outputs.length ∣ eval a ts := by
    have hc := cancel_sound _ a _ _ _ h.2
    rw [perm_eval a _ ts (List.mergeSort_perm _ _)] at hc
    simpa using hc
  simp only [ts, eval_append, hz, Int.add_zero, eval_goal, Int.one_mul] at hd
  apply unique
  · simp [Circuit.eval]
  · apply Int.sub_eq_zero.mp
    apply Int.eq_zero_of_dvd_of_natAbs_lt_natAbs hd
    have hl := bounds (g.eval Prod.fst x)
    have hr := bounds (g.eval Prod.snd x)
    simp only [a, Circuit.eval, List.length_map] at hl hr ⊢
    omega

end NetX.Algebra
