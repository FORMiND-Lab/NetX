import Lean.Data.Json
import NetX.Extension

open Lean NetX

private def read (path : String) : IO Json := do
  IO.ofExcept (Json.parse (← IO.FS.readFile path))

private def load (extra : Array Pair) : IO (Circuit × List Step) := do
  let (n, gates, outputs) ← IO.ofExcept (fromJson? (← read "circuit.json") :
    Except String (Nat × Array Pair × List Pair))
  let plan ← IO.ofExcept (fromJson? (← read "plan.json") :
    Except String (List (List Pair × List Nat)))
  let g : Circuit := ⟨n,gates,outputs⟩
  unless g.valid do throw (IO.userError "invalid circuit")
  unless plan.length ≤ 256 && plan.all (fun (ps, cs) =>
      !ps.isEmpty && cs.length ≤ 8 && cs.all (fun c => 0 < c && c ≤ n) &&
      ps.all (fun (l,r) => l/2 ≤ n + gates.size + extra.size && r/2 ≤ n + gates.size + extra.size)) do
    throw (IO.userError "invalid proof plan")
  unless (plan.map fun (_,cs) => 2 ^ cs.length).sum ≤ 256 do
    throw (IO.userError "too many queries")
  return (g, plan.map fun (ps,cs) => ⟨ps,cs⟩)

def main (args : List String) : IO UInt32 := do
  let combined := args == ["emit-algebra"] || args == ["check-algebra"]
  let extra : Array Pair ← if combined then IO.ofExcept (fromJson? (← read "extra.json"))
    else pure #[]
  let (g, steps) ← load extra
  unless (g.extend extra).valid do throw (IO.userError "invalid extension")
  let qs := queries steps []
  match args with
  | ["emit"] | ["emit-algebra"] =>
    let base := baseCNF (g.extend extra)
    let mut bytes := 0
    for (q,i) in qs.zipIdx do
      let data := (q.cnf base).dimacs
      bytes := bytes + data.utf8ByteSize
      if bytes > 256 * 1024 * 1024 then throw (IO.userError "CNF budget exceeded")
      IO.FS.writeFile s!"{i}.cnf" data
    IO.println s!"QUERIES {qs.length}"
    return 0
  | ["check"] | ["check-algebra"] =>
    let proofs ← (List.range qs.length).mapM (fun i => IO.FS.readBinFile s!"{i}.lrat")
    let ok ← if combined then do
        let ms ← IO.ofExcept (fromJson? (← read "multiples.json"))
        pure (checkCombined g extra steps proofs ms)
      else pure (checkRecovery g steps proofs)
    if ok then
      IO.println s!"VERIFIED {qs.length}"
      return 0
    IO.eprintln "incomplete coverage or invalid proof"
    return 1
  | _ => throw (IO.userError "expected emit or check")
