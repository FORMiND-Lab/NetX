//! Equality saturation for NetX word-level expressions.
//!
//! stdin (JSON): {"exprs": {"out1": "(+ a b)", ...}, "bools": ["c1", ...],
//!                "node_limit": 20000, "iter_limit": 8, "time_limit": 10.0}
//! stdout (JSON): {"roots": {"out1": cid, ...},
//!                 "classes": {"cid": [["op", [child_cid, ...]], ...]}}
//!
//! Ops: + - * neg << >> < <= > >= == != ite mod pow, i64 consts, symbols.

use egg::*;
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};
use std::io::Read;

define_language! {
    enum Expr {
        "+" = Add([Id; 2]),
        "-" = Sub([Id; 2]),
        "*" = Mul([Id; 2]),
        "neg" = Neg([Id; 1]),
        "<<" = Shl([Id; 2]),
        ">>" = Shr([Id; 2]),
        "<" = Lt([Id; 2]),
        "<=" = Le([Id; 2]),
        ">" = Gt([Id; 2]),
        ">=" = Ge([Id; 2]),
        "==" = Eq([Id; 2]),
        "!=" = Ne([Id; 2]),
        "ite" = Ite([Id; 3]),
        "mod" = Mod([Id; 2]),
        "pow" = Pow([Id; 2]),
        Num(i64),
        Symbol(Symbol),
    }
}

#[derive(Default, Clone)]
struct Anal {
    bools: HashSet<Symbol>,
}

#[derive(Debug, Clone, PartialEq)]
struct Data {
    cnst: Option<i64>,
    boolish: bool,
}

impl Analysis<Expr> for Anal {
    type Data = Data;

    fn make(egraph: &EGraph<Expr, Anal>, enode: &Expr) -> Data {
        let c = |i: &Id| egraph[*i].data.cnst;
        let cnst = match enode {
            Expr::Num(n) => Some(*n),
            Expr::Add([a, b]) => c(a).zip(c(b)).and_then(|(x, y)| x.checked_add(y)),
            Expr::Sub([a, b]) => c(a).zip(c(b)).and_then(|(x, y)| x.checked_sub(y)),
            Expr::Mul([a, b]) => c(a).zip(c(b)).and_then(|(x, y)| x.checked_mul(y)),
            Expr::Neg([a]) => c(a).and_then(|x| x.checked_neg()),
            _ => None,
        };
        let boolish = match enode {
            Expr::Num(n) => *n == 0 || *n == 1,
            Expr::Symbol(s) => egraph.analysis.bools.contains(s),
            Expr::Lt(..) | Expr::Le(..) | Expr::Gt(..) | Expr::Ge(..)
            | Expr::Eq(..) | Expr::Ne(..) => true,
            Expr::Ite([_, t, f]) => {
                egraph[*t].data.boolish && egraph[*f].data.boolish
            }
            Expr::Mul([a, b]) => {
                egraph[*a].data.boolish && egraph[*b].data.boolish
            }
            _ => false,
        };
        Data { cnst, boolish }
    }

    fn merge(&mut self, a: &mut Data, b: Data) -> DidMerge {
        let mut ch = DidMerge(false, false);
        if a.cnst.is_none() && b.cnst.is_some() {
            a.cnst = b.cnst;
            ch.0 = true;
        }
        if !a.boolish && b.boolish {
            a.boolish = true;
            ch.0 = true;
        }
        ch
    }

    fn modify(egraph: &mut EGraph<Expr, Anal>, id: Id) {
        if let Some(c) = egraph[id].data.cnst {
            let nid = egraph.add(Expr::Num(c));
            egraph.union(id, nid);
        }
    }
}

fn is_bool(v: &'static str) -> impl Fn(&mut EGraph<Expr, Anal>, Id, &Subst) -> bool {
    let var: Var = v.parse().unwrap();
    move |eg, _, subst| eg[subst[var]].data.boolish
}

fn rules() -> Vec<Rewrite<Expr, Anal>> {
    let mut r: Vec<Rewrite<Expr, Anal>> = vec![
        rewrite!("add-comm"; "(+ ?a ?b)" => "(+ ?b ?a)"),
        rewrite!("mul-comm"; "(* ?a ?b)" => "(* ?b ?a)"),
        rewrite!("add-assoc"; "(+ (+ ?a ?b) ?c)" => "(+ ?a (+ ?b ?c))"),
        rewrite!("mul-assoc"; "(* (* ?a ?b) ?c)" => "(* ?a (* ?b ?c))"),
        rewrite!("add-zero"; "(+ ?a 0)" => "?a"),
        rewrite!("mul-one"; "(* ?a 1)" => "?a"),
        rewrite!("mul-zero"; "(* ?a 0)" => "0"),
        rewrite!("sub-canon"; "(- ?a ?b)" => "(+ ?a (neg ?b))"),
        rewrite!("add-neg"; "(+ ?a (neg ?b))" => "(- ?a ?b)"),
        rewrite!("neg-neg"; "(neg (neg ?a))" => "?a"),
        rewrite!("neg-mul"; "(neg ?a)" => "(* -1 ?a)"),
        rewrite!("mul-neg1"; "(* -1 ?a)" => "(neg ?a)"),
        rewrite!("distr"; "(* ?a (+ ?b ?c))" => "(+ (* ?a ?b) (* ?a ?c))"),
        rewrite!("factor"; "(+ (* ?a ?b) (* ?a ?c))" => "(* ?a (+ ?b ?c))"),
        rewrite!("ite-same"; "(ite ?c ?a ?a)" => "?a"),
        rewrite!("ite-hoist-add"; "(ite ?c (+ ?x ?t) (+ ?y ?t))" => "(+ (ite ?c ?x ?y) ?t)"),
        rewrite!("ite-unhoist-add"; "(+ (ite ?c ?x ?y) ?t)" => "(ite ?c (+ ?x ?t) (+ ?y ?t))"),
        rewrite!("ite-hoist-mul"; "(ite ?c (* ?x ?t) (* ?y ?t))" => "(* (ite ?c ?x ?y) ?t)"),
    ];
    r.push(rewrite!("bool-mul-ite"; "(* ?b ?x)" => "(ite ?b ?x 0)"
                    if is_bool("?b")));
    r.push(rewrite!("bool-ite-mul"; "(ite ?b ?x 0)" => "(* ?b ?x)"
                    if is_bool("?b")));
    r.push(rewrite!("bool-guard-add"; "(+ (* ?b ?x) ?y)" => "(ite ?b (+ ?x ?y) ?y)"
                    if is_bool("?b")));
    r.push(rewrite!("bool-idem"; "(* ?b ?b)" => "?b" if is_bool("?b")));
    r.push(rewrite!("bool-not"; "(- 1 ?b)" => "(== ?b 0)" if is_bool("?b")));
    r
}

#[derive(Deserialize)]
struct Input {
    exprs: HashMap<String, String>,
    #[serde(default)]
    bools: Vec<String>,
    #[serde(default = "d_nodes")]
    node_limit: usize,
    #[serde(default = "d_iters")]
    iter_limit: usize,
    #[serde(default = "d_time")]
    time_limit: f64,
}
fn d_nodes() -> usize { 20_000 }
fn d_iters() -> usize { 8 }
fn d_time() -> f64 { 10.0 }

#[derive(Serialize)]
struct Output {
    roots: HashMap<String, usize>,
    classes: HashMap<String, Vec<(String, Vec<usize>)>>,
}

fn main() {
    let mut buf = String::new();
    std::io::stdin().read_to_string(&mut buf).unwrap();
    let inp: Input = serde_json::from_str(&buf).unwrap();

    let anal = Anal {
        bools: inp.bools.iter().map(|s| Symbol::from(s.as_str())).collect(),
    };
    let mut egraph: EGraph<Expr, Anal> = EGraph::new(anal);
    let mut roots: HashMap<String, Id> = HashMap::new();
    for (name, s) in &inp.exprs {
        let re: RecExpr<Expr> = s.parse().unwrap();
        roots.insert(name.clone(), egraph.add_expr(&re));
    }
    egraph.rebuild();

    let runner = Runner::default()
        .with_egraph(egraph)
        .with_node_limit(inp.node_limit)
        .with_iter_limit(inp.iter_limit)
        .with_time_limit(std::time::Duration::from_secs_f64(inp.time_limit))
        .run(&rules());
    let eg = runner.egraph;

    let mut classes: HashMap<String, Vec<(String, Vec<usize>)>> = HashMap::new();
    for class in eg.classes() {
        let cid = usize::from(eg.find(class.id));
        let entry = classes.entry(cid.to_string()).or_default();
        for node in &class.nodes {
            let op = node.to_string();
            let ch: Vec<usize> = node.children().iter()
                .map(|i| usize::from(eg.find(*i))).collect();
            entry.push((op, ch));
        }
    }
    let out = Output {
        roots: roots.into_iter()
            .map(|(k, v)| (k, usize::from(eg.find(v)))).collect(),
        classes,
    };
    println!("{}", serde_json::to_string(&out).unwrap());
}
