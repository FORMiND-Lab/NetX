"""Necessary original-path cycle clauses plus exact typed cycle rejection.

Old-source imports keep their old driver even when that net is repaired.
Actual/new references follow a repair if selected, else the original value.
Original paths give sound necessary clauses, not a complete acyclicity proof.
"""
from collections import deque


def original_paths(cnf,nl,targets,options,choices,selected,*,work_limit=2000000,check=lambda:None):
    users={}
    for gate in nl.gates:
        for n in gate.ins:users.setdefault(n,[]).append(gate.out)
    by_target={};work=clauses=forbidden=truncated=0
    for option,v in zip(options,choices):
        check();target=option['target']
        if target not in by_target:
            parents={target:None};todo=deque([target])
            while todo and work<work_limit:
                n=todo.popleft()
                for out in users.get(n,[]):
                    work+=1
                    if out not in parents:parents[out]=n;todo.append(out)
                if work%256==0:check()
            if todo:truncated+=1
            by_target[target]=parents
        parents=by_target[target]
        sources=[(n,False) for n in option.get('old_inputs',option['inputs'])]+[(n,True) for n in option.get('new_inputs',[])]
        for source,actual in sources:
            if source not in parents:continue
            if source==target:
                if actual:cnf.add([-v]);clauses+=1;forbidden+=1
                continue
            path=[];n=source
            while n is not None:path.append(n);n=parents[n]
            # Selecting an internal actual fanin can break this original path.
            # Selecting an old source itself never disconnects its retained
            # driver. An actual source can be intercepted at the source too.
            cuts=[selected[n] for n in path[1:-1] if n in selected]
            if actual and source in selected:cuts.append(selected[source])
            cnf.add([-v,*dict.fromkeys(cuts)]);clauses+=1;forbidden+=int(not cuts)
    return {'work':work,'work_limit':work_limit,'clauses':clauses,'directly_forbidden_options':forbidden,'truncated_target_searches':truncated,'scope':'Necessary original-path cycle clauses only; omitted paths remain subject to exact actual selected-graph rejection.'}


def cycle_clause(nl,chosen,choice_ids,selected):
    by_target={o['target']:(o,v) for o,v in zip(chosen,choice_ids)}
    def actual(n):return (('new',n),None) if n in by_target else (('old',n),n if n in selected else None)
    deps={('old',g.out):[actual(n) for n in g.ins] for g in nl.gates}
    for t,(option,v) in by_target.items():
        deps['new',t]=[(('old',n),None) for n in option.get('old_inputs',option['inputs'])]+[actual(n) for n in option.get('new_inputs',[])]
    color={};positions={};path=[];edges=[]
    for root in deps:
        if color.get(root):continue
        stack=[(root,iter(deps[root]))];color[root]=1;positions[root]=len(path);path.append(root)
        while stack:
            node,children=stack[-1]
            try:child,intercept=next(children)
            except StopIteration:
                color[node]=2;positions.pop(node);path.pop();stack.pop()
                if edges:edges.pop()
                continue
            if color.get(child)==1:
                start=positions[child];cycle=path[start:];clause=[-by_target[n][1] for kind,n in cycle if kind=='new']
                clause += [selected[n] for n in edges[start:]+[intercept] if n is not None]
                return list(dict.fromkeys(clause)),cycle
            if color.get(child,0)==0:
                color[child]=1;positions[child]=len(path);path.append(child);edges.append(intercept);stack.append((child,iter(deps.get(child,[]))))
    return None,None


def pair_cycles(cnf,options,choices,*,clause_limit=50000,work_limit=2000000,check=lambda:None):
    by_target={};clauses=set();work=0
    for option,v in zip(options,choices):by_target.setdefault(option['target'],[]).append((option,v))
    for option,v in zip(options,choices):
        check();target=option['target']
        for other in option.get('new_inputs',[]):
            if other==target:clauses.add((-v,));continue
            for peer,pv in by_target.get(other,[]):
                work+=1
                if work>work_limit or len(clauses)>=clause_limit:break
                if target in peer.get('new_inputs',[]):clauses.add(tuple(sorted((-v,-pv))))
            if work>work_limit or len(clauses)>=clause_limit:break
        if work>work_limit or len(clauses)>=clause_limit:break
    for clause in sorted(clauses):cnf.add(list(clause))
    return {'work':work,'work_limit':work_limit,'clauses':len(clauses),'clause_limit':clause_limit,'truncated':work>work_limit or len(clauses)>=clause_limit,'scope':'Direct selected new-reference one/two-cycles only; every emitted candidate still requires exact full selected-graph cycle rejection.'}


def new_orders(cnf,targets,options,choices,selected,*,edge_level_limit=500000,check=lambda:None):
    """Necessary unary depth witnesses for direct selected new-output edges.

    Only patch-to-patch dependencies are ranked. Old G1 paths still need exact
    selected-graph rejection. A bounded subset of edges preserves all valid
    programs while leaving omitted cycles to the same exact rejection oracle.
    """
    edges={}
    for option,v in zip(options,choices):
        for source in option.get('new_inputs',[]):
            if source in selected:edges.setdefault((source,option['target']),[]).append(v)
    if not edges:return {'edges_total':0,'edges_encoded':0,'levels':0,'edge_level_limit':edge_level_limit}
    nodes=sorted({n for edge in edges for n in edge});levels=max(1,len(nodes)-1);limit=max(0,edge_level_limit//levels)
    chosen=sorted(edges,key=lambda e:(-len(edges[e]),e))[:limit];ranks={n:[cnf.new_var() for _ in range(levels)] for n in nodes}
    for row in ranks.values():
        for a,b in zip(row,row[1:]):cnf.add([-b,a])
    for source,target in chosen:
        check();used=cnf.new_var();cnf.gate_or(used,edges[source,target]);prefix=[-used,-selected[source]]
        cnf.add(prefix+[ranks[target][0]])
        for a,b in zip(ranks[source],ranks[target][1:]):cnf.add(prefix+[-a,b])
        cnf.add(prefix+[-ranks[source][-1]])
    return {'edges_total':len(edges),'edges_encoded':len(chosen),'levels':levels,'edge_levels':len(chosen)*levels,'edge_level_limit':edge_level_limit,'scope':'Necessary depth order only for direct selected new references. Every acyclic program has a witness. Omitted edges and old-driver paths still use exact selected-graph cycle rejection.'}


def conditional_orders(cnf,nl,targets,options,choices,selected,*,node_limit=512,edge_level_limit=500000,check=lambda:None):
    """Unary depths for the full old/actual dependency graph, when bounded.

    All possible original paths to patch supports and unselected target drivers
    are represented. Bounded omitted edges weaken this necessary filter only;
    exact actual-graph cycle rejection remains mandatory after selection.
    """
    from .functional import _forward_reachable
    driver=nl.driver_map();target_set=set(targets);sources=set(target_set)&set(driver)
    for option in options:sources.update(option['inputs'])
    needed=nl.fanin_cone(list(sources))[0] if sources else set();old=set(driver)&set(needed)&_forward_reachable(nl,target_set)
    nodes=[('old',n) for n in sorted(old)]+[('actual',n) for n in targets];node_set=set(nodes);levels=max(1,len(nodes)-1)
    if len(nodes)>node_limit:return {'nodes':len(nodes),'node_limit':node_limit,'edges_encoded':0,'reason':'rank node bound; exact selected-graph rejection still mandatory'}
    edges={}
    def add(parent,child,condition=None):
        if parent not in node_set:return
        if condition is None:edges[parent,child]=None
        elif (parent,child) not in edges:edges[parent,child]=[condition]
        elif edges[parent,child] is not None:edges[parent,child].append(condition)
    for n in sorted(old):
        for x in driver[n].ins:add(('actual',x) if x in target_set else ('old',x),('old',n))
    for t in targets:add(('old',t),('actual',t),-selected[t])
    for option,v in zip(options,choices):
        for n in option.get('old_inputs',option['inputs']):add(('old',n),('actual',option['target']),v)
        for n in option.get('new_inputs',[]):add(('actual',n) if n in target_set else ('old',n),('actual',option['target']),v)
    chosen=sorted(edges,key=lambda e:(edges[e] is not None,-len(edges[e] or []),e))[:edge_level_limit//levels];ranks={n:[cnf.new_var() for _ in range(levels)] for n in nodes}
    for row in ranks.values():
        for a,b in zip(row,row[1:]):cnf.add([-b,a])
    for parent,child in chosen:
        check();conditions=edges[parent,child]
        if conditions is None:prefix=[]
        elif len(set(conditions))==1:prefix=[-conditions[0]]
        else:used=cnf.new_var();cnf.gate_or(used,list(dict.fromkeys(conditions)));prefix=[-used]
        if parent==child:cnf.add(prefix);continue
        cnf.add(prefix+[ranks[child][0]])
        for a,b in zip(ranks[parent],ranks[child][1:]):cnf.add(prefix+[-a,b])
        cnf.add(prefix+[-ranks[parent][-1]])
    return {'nodes':len(nodes),'node_limit':node_limit,'levels':levels,'edges_total':len(edges),'edges_encoded':len(chosen),'edge_levels':len(chosen)*levels,'edge_level_limit':edge_level_limit,'scope':'Necessary old/actual unary depth constraints; omitted edges remain subject to exact selected-graph rejection. Every acyclic complete graph has a rank witness.'}
