import NetX.Trace

/-- info: 'NetX.checkRecovery_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms NetX.checkRecovery_sound

/-- info: 'NetX.checkCombined_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms NetX.checkCombined_sound

/-- info: 'NetX.bridge' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms NetX.bridge

/-- info: 'NetX.checked_trace' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in
#print axioms NetX.checked_trace

-- Observations at the initial state alone do not establish a trace invariant.
example :
    let hold := fun (s : Bool) (_ : Unit) => (s, s)
    let toggle := fun (s : Bool) (_ : Unit) => (!s, s)
    NetX.trace hold false [()] = NetX.trace toggle false [()] ∧
    NetX.trace hold false [(),()] ≠ NetX.trace toggle false [(),()] := by decide
