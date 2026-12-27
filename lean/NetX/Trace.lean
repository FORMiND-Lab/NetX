import NetX.Extension

/-!
Composing complete one-step proofs. The state encoding, observation and
initialization are explicit. Binding clocked RTL to these functions is a
separate obligation and is outside the combinational command line.
-/
namespace NetX

inductive Evidence where
  | lrat (steps : List Step) (proofs : List ByteArray)
  | combined (extra : Array Pair) (steps : List Step)
      (proofs : List ByteArray) (ms : List Algebra.Multiple)

def Evidence.check (g : Circuit) : Evidence → Bool
  | .lrat steps proofs => checkRecovery g steps proofs
  | .combined extra steps proofs ms => checkCombined g extra steps proofs ms

theorem Evidence.sound (g : Circuit) (e : Evidence) (h : e.check g) :
    ∀ x, g.eval Prod.fst x = g.eval Prod.snd x := by
  cases e with
  | lrat s ps => exact checkRecovery_sound g s ps h
  | combined gs s ps ms => exact checkCombined_sound g gs s ps ms h

theorem bridge (g k : Circuit) (eg ek : Evidence) (hg : eg.check g) (hk : ek.check k)
    (middle : g.eval Prod.snd = k.eval Prod.fst) :
    ∀ x, g.eval Prod.fst x = k.eval Prod.snd x := by
  intro x
  exact (eg.sound g hg x).trans ((congrFun middle x).trans (ek.sound k hk x))

variable {S T I O : Type}

def trace (step : S → I → S × O) (s : S) : List I → List O
  | [] => []
  | i :: is =>
    let (s', o) := step s i
    o :: trace step s' is

theorem trace_induction (f : S → I → S × O) (g : T → I → T × O)
    (R : S → T → Prop) (s : S) (t : T) (init : R s t)
    (preserve : ∀ a b i, R a b → R (f a i).1 (g b i).1)
    (observe : ∀ a b i, R a b → (f a i).2 = (g b i).2) :
    ∀ inputs, trace f s inputs = trace g t inputs := by
  intro inputs
  induction inputs generalizing s t with
  | nil => rfl
  | cons i is ih =>
    simp only [trace]
    rw [observe s t i init, ih _ _ (preserve s t i init)]

theorem checked_trace (g : Circuit) (e : Evidence) (h : e.check g)
    (encode : S → I → Valuation) (decode : List Bool → S × O) (s : S) :
    ∀ inputs,
      trace (fun a i => decode (g.eval Prod.fst (encode a i))) s inputs =
      trace (fun a i => decode (g.eval Prod.snd (encode a i))) s inputs := by
  apply trace_induction _ _ Eq _ _ rfl
  · intro a b i hab
    rw [hab, e.sound g h]
  · intro a b i hab
    rw [hab, e.sound g h]

end NetX
