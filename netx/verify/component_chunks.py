"""Scope-bound local facts about actual module bodies and original free cuts.

The caller chooses raw controls and a range, never the proof status. Only the
application host may supply authenticated saved chunks to an artifact check.
No expression semantics, IR admissions or whole-artifact claim are made here.
"""
from __future__ import annotations
from collections import Counter
import hashlib, math, re, subprocess, time, tempfile
from pathlib import Path
from netx.api.session import Session
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Word
from netx.contracts.decomposition import MAX_COMPONENT_CONTEXTS, validate
from netx.domain.identity import canonical, digest
from netx.poly.adders import _snapshot, view_digest
from netx.verify.component_graphs import ComponentStructure, join_actual_module
from netx.verify.cofactor import circuit
from netx.verify.control_transfer import transfer_signatures
from netx.verify.decomposition import Components
from netx.verify.rtl_text import WordClosureUnsupported, closed_word_module, lower_text, validate_text
from netx.verify.bit_refine import prove_pair
from netx.verify.native_bdd import prove_pair as native_bdd

CLAIM = 'actual-component-raw-partition-v1'
_MAX_LEAF_TRACE_BYTES = 24 * 1024 * 1024
_MAX_PROVED_VIEW_CACHE = 1024


def identity(source_sha, artifact_sha, proposal, row):
    return {'claim_kind': CLAIM, 'original_source_sha256': source_sha,
            'artifact_sha256': artifact_sha, 'proposal_digest': digest(proposal),
            **{k: row[k] for k in ('word','module','instance_path','source_target_bits',
                                  'source_input_binding','view_digest','actual_aig_sha256')}}


def schema(pair, controls):
    if (type(controls) is not list or not controls or len(controls)>14
            or any(type(x) is not str for x in controls) or len(set(controls))!=len(controls)):
        raise ValueError('distinct whole raw control names required')
    words={w.name:w for w in pair.in_words}
    if not set(controls)<=set(words):raise ValueError('controls must be independent original/free-cut inputs')
    selected=[words[n] for n in controls]
    if any(not 1<=w.width<=9 for w in selected) or sum(w.width for w in selected)>14:
        raise ValueError('raw partition bounded by14 bits and9-bit words')
    bits=[b for w in selected for b in w.bits]
    if len(set(bits))!=len(bits) or not set(bits)<=set(pair.pis):raise ValueError('controls must be distinct independent PI bits')
    return [{'name':w.name,'width':w.width} for w in selected]


def assignment(controls,index):
    values={}
    for w in reversed(controls):
        values[w['name']]=index & ((1<<w['width'])-1);index >>= w['width']
    if index:raise ValueError('raw control index outside domain')
    return values


def pair_at(pair,controls,index):
    """Specialize a validated actual pair without duplicating its graph."""
    width=pair.out_words[0].width
    view,word=circuit(pair,Word('all_paired_bits',list(pair.pos),False),assignment(controls,index))
    view.out_words=[Word(pair.out_words[0].name,word.bits[:width],False),
                    Word(pair.out_words[1].name,word.bits[width:],False)]
    view.pos=list(word.bits)
    # Fresh BDD proofs validate this output. Cached proofs compare its exact
    # graph identity with the already validated view from the original proof.
    return view


class _CofactorViews:
    """Build an exact residual graph once per cached transfer class."""

    def __init__(self, pair, controls):
        self.pair = pair
        self.controls = controls
        self.signatures = transfer_signatures(pair, controls)
        self.digests = {}
        self.input_bits = len(pair.pis) - sum(control['width'] for control in controls)
        self.output_bits = pair.out_words[0].width

    def at(self, index):
        if self.signatures is None:
            view = pair_at(self.pair, self.controls, index)
            return view, view_digest(view)
        signature = self.signatures[index]
        cached = self.digests.get(signature)
        if cached is not None:
            return None, cached
        view = pair_at(self.pair, self.controls, index)
        checksum = view_digest(view)
        if len(self.digests) < _MAX_PROVED_VIEW_CACHE:
            self.digests[signature] = checksum
        return view, checksum


def prepare(session,text,proposal,word,remaining):
    return prepare_pairs(session, text, proposal, {word}, remaining)[word]


def _candidate_interface(text, root, remaining):
    try:
        ports = closed_word_module(text, remaining())['ports']
        inputs = [bit for p in ports.values() if p['direction'] == 'input' for bit in p['bits']]
        if (all(re.fullmatch(r'[A-Za-z_][\w$]*', name) and not p.get('offset') and not p.get('upto')
                for name, p in ports.items()) and len(set(inputs)) == len(inputs)
                and all(type(bit) is int for bit in inputs)):
            return {(name, len(p['bits']), p['direction'] == 'input') for name, p in ports.items()}
    except (WordClosureUnsupported, subprocess.CalledProcessError):
        pass
    # The mapped frontend also handles noncanonical public names and ranges.
    candidate = lower_text(text, root / 'candidate.aig', remaining())
    return {(w.name, w.width, w.is_input) for w in candidate.in_words + candidate.out_words}


def prepare_pairs(session,text,proposal,words,remaining):
    validate(proposal);validate_text(text)
    pending=set(words);pairs={}
    if not pending:raise ValueError('select at least one component word')
    if session.states or session.focus_spec:raise ValueError('requires original combinational source')
    fresh=Session(session.path,session.seed);fresh.fold_path=None
    if fresh.states:raise ValueError('requires original combinational source')
    fresh.words={};fresh.entries={};fresh.solved={};fresh.proof_links={};base=_snapshot(fresh.base)
    with tempfile.TemporaryDirectory(prefix='netx-component-chunk-') as directory:
        root=Path(directory)
        expected={(w.name,w.width,w.is_input) for w in base.in_words+base.out_words}
        if _candidate_interface(text,root,remaining)!=expected:raise ValueError('actual candidate public interface mismatch')
        front=Components(text,proposal['entries'],remaining());owned=set()
        for entry in proposal['entries']:
            remaining();name=entry['name']
            if 'group' in entry:
                fresh.group(name,entry['group']);continue
            fresh._new_name(name);bits=[fresh._net(b) for b in entry['bits']]
            if (len(set(bits))!=len(bits) or set(bits)&(set(base.pis)|owned)
                    or not set(bits)<=set(base.driver_map())):raise ValueError('component target must have distinct fresh driven original bits')
            owned.update(bits);target=Word(name,bits,False);selected=front.bindings[name]
            ports=dict(selected['inputs']);available={w.name:w for w in fresh._current_words()}
            if not set(ports)<=set(available) or len(set(ports.values()))!=len(ports):raise ValueError('component binding must use distinct ports and prior original words')
            if selected['output'] in ports.values():raise ValueError('component output/input port collision')
            if name in pending:
                view=_snapshot(fresh._block(target,uses=set(ports)))
                front.to_aig(text,selected['module'],root/'actual.aig',remaining())
                actual=_snapshot(parse_aiger(str(root/'actual.aig')))
                pair=join_actual_module(view,target,actual,{port:available[n] for n,port in ports.items()},selected['output'])
                row={'word':name,'module':selected['module'],'instance_path':selected['instance_path'],
                     'source_target_bits':list(bits),'source_input_binding':{n:list(available[n].bits) for n in sorted(ports)},
                     'view_digest':view_digest(pair),'actual_aig_sha256':hashlib.sha256((root/'actual.aig').read_bytes()).hexdigest()}
                pairs[name]=pair,row
                pending.remove(name)
                remaining()
                if not pending:
                    return pairs
            fresh._enter(name,{k:v for k,v in entry.items() if k not in ('name','component')})
    raise ValueError('selected word is not a component')


def plan_reuse(session, text, proposal, schedule, remaining):
    """Suggest representatives for equal structures in decomposition order."""
    counts = Counter(spec['contexts'] for spec in schedule)
    words = {spec['word'] for spec in schedule if counts[spec['contexts']] > 1}
    if not words:
        return {}
    structure = ComponentStructure()
    representatives, reused = {}, {}
    for name, (pair, _) in prepare_pairs(session, text, proposal, words, remaining).items():
        match = structure.match_key(pair, remaining)
        if match is not None:
            key, _ = match
            first = representatives.setdefault(key, name)
            if first != name:
                reused[name] = first
    return reused


def prove(session,verilog,decomposition,word,controls,start,count,budget_s=120.,*,allow_prefix=False,deadline_monotonic=None):
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .001<=budget_s<=1800:
        raise ValueError('finite component chunk budget required')
    if type(start) is not int or start<0 or type(count) is not int or not 1<=count<=MAX_COMPONENT_CONTEXTS:
        raise ValueError(f'nonnegative start and chunk count 1..{MAX_COMPONENT_CONTEXTS} required')
    if type(allow_prefix) is not bool:
        raise ValueError('allow_prefix must be Boolean')
    began=time.monotonic();deadline=min(began+budget_s,deadline_monotonic) if deadline_monotonic is not None else began+budget_s
    # Reserve time for hashing, serializing and returning a bounded trace.
    # The hard deadline still applies to the entire response.
    solve_deadline = deadline
    if allow_prefix:
        solve_deadline -= min(10., (deadline-began)/10)
    def remaining():
        left=deadline-time.monotonic()
        if left<=0:raise TimeoutError('complete component chunk deadline')
        return left
    source=Path(session.path);source_sha=hashlib.sha256(source.read_bytes()).hexdigest()
    pair,row=prepare(session,verilog,decomposition,word,remaining)
    cs=schema(pair,controls);planned=1<<sum(w['width'] for w in cs)
    if start+count>planned:raise ValueError('chunk range outside complete raw domain')
    if len(pair.pis)>256 or len(pair.gates)>20000:raise ValueError('component chunk graph bound')
    ident=identity(source_sha,hashlib.sha256(verilog.encode()).hexdigest(),decomposition,row)
    out={'status':'unknown','complete':False,'claim_kind':CLAIM,'identity':ident,'scope_key':digest(ident),
         'controls':cs,'planned':planned,'start':start,'count':count,'leaves':[],
         'bdd_calls':0,'native_bdd_calls':0,'native_bdd_proofs':0,'identical_cofactors_reused':0,
         'proof_admission':False,'overlay_admission':False,'artifact_status':'not_checked',
         'scope':'Only selected raw control range of this exact actual component pair; every other independent bit is universal. Full artifact/source bridge/wiring not checked.'}
    proved_views = {}
    cofactor_views = _CofactorViews(pair, cs)
    trace_bytes = 0
    for index in range(start,start+count):
        leaf_start=time.monotonic()
        if leaf_start>=solve_deadline:break
        leaf_deadline=min(solve_deadline,leaf_start+120.)
        view, vd = cofactor_views.at(index)
        left=leaf_deadline-time.monotonic()
        if left<=0:break
        first = proved_views.get(vd)
        if first is None:
            if view is None:
                view = pair_at(pair, cs, index)
            native = None
            if len(view.pis) > 25 and len(view.gates) >= 512 and left >= 0.5:
                # Larger residual gate graphs amortize native startup even
                # when a raw control partition leaves only a few data words.
                native = native_bdd(view, min(2., left/4.))
                out['native_bdd_calls'] += 1
            if native is not None and native['status'] == 'proved':
                r = native
                out['native_bdd_proofs'] += 1
            else:
                left = leaf_deadline - time.monotonic()
                if left <= 0:
                    break
                r=prove_pair(view,left,max_depth=2,cofactored=True)
                if native is not None:
                    r['native_attempt'] = native
                out['bdd_calls'] += 1
        else:
            r={'status':'proved','complete':True,'method':'identical-proved-cofactor',
               'first_proved_index':first,'source_view_digest':vd,
               'input_bits':cofactor_views.input_bits,'compared_output_bits':cofactor_views.output_bits}
            out['identical_cofactors_reused'] += 1
        accepted=r['status']=='proved' and r['complete']
        leaf={'index':index,'fixed':assignment(cs,index),'view_digest':vd,
              'accepted':accepted,'proof':r,'seconds':time.monotonic()-leaf_start}
        trace_bytes += len(canonical(leaf).encode()) + 1
        if trace_bytes>_MAX_LEAF_TRACE_BYTES:
            out['reason']='component chunk trace size limit; choose a smaller interval'
            break
        out['leaves'].append(leaf)
        if time.monotonic()>=leaf_deadline:out['leaves'][-1]['accepted']=False
        if not out['leaves'][-1]['accepted']:break
        if first is None and len(proved_views)<_MAX_PROVED_VIEW_CACHE:
            proved_views[vd] = index
    remaining()
    if hashlib.sha256(source.read_bytes()).hexdigest()!=source_sha:raise ValueError('original source changed during component chunk')
    leaves = out['leaves']
    if allow_prefix and len(leaves)>1 and not leaves[-1]['accepted']:
        leaves.pop()
    if len(leaves)==count and all(r['accepted'] for r in leaves):
        out.update(status='proved',complete=True)
    elif allow_prefix and leaves and all(r['accepted'] for r in leaves):
        out.update(status='proved',complete=True,count=len(leaves),requested_count=count,
                   reason=out.get('reason','complete proof of a shorter prefix'))
    out['leaves_digest']=digest(out['leaves']);out['seconds']=time.monotonic()-began
    if time.monotonic()>=deadline:out.update(status='unknown',complete=False,reason='late complete chunk metadata')
    return out


def reuse(pair,ident,chunks,remaining):
    selected=[r for r in chunks if r['result']['identity']['word']==ident['word']]
    if not selected:return None
    covered=None;cs=None;used=[]
    for saved in selected:
        remaining();r=saved['result']
        if (r['identity']!=ident or r['scope_key']!=digest(ident) or r['claim_kind']!=CLAIM
                or r['status']!='proved' or not r['complete']):raise ValueError('component chunk scope/proof mismatch')
        controls=schema(pair,[w['name'] for w in r['controls']]);planned=1<<sum(w['width'] for w in controls)
        if controls!=r['controls'] or planned!=r['planned']:raise ValueError('component chunk domain mismatch')
        if cs is None:
            cs = controls
            covered = bytearray(planned)
            cofactor_views = _CofactorViews(pair, cs)
        if cs!=controls:raise ValueError('component chunks use different control schemas')
        start,count=r['start'],r['count']
        if type(start) is not int or type(count) is not int or not 0<=start<planned or not 1<=count<=MAX_COMPONENT_CONTEXTS or start+count>planned:
            raise ValueError('invalid saved chunk range')
        if len(r['leaves'])!=count or digest(r['leaves'])!=r['leaves_digest']:raise ValueError('saved chunk leaf integrity failure')
        earlier_proofs = {}
        for index,leaf in zip(range(start,start+count),r['leaves']):
            remaining();_,vd=cofactor_views.at(index);proof=leaf['proof']
            if (covered[index] or leaf['index']!=index or leaf['fixed']!=assignment(cs,index)
                    or not leaf['accepted'] or leaf['seconds']>=120.
                    or leaf['view_digest']!=vd or proof['source_view_digest']!=vd
                    or proof['status']!='proved' or not proof['complete']
                    or proof['input_bits']!=cofactor_views.input_bits
                    or proof['compared_output_bits']!=cofactor_views.output_bits):
                raise ValueError('overlapping, late or mismatched saved chunk leaf')
            if proof.get('method')=='identical-proved-cofactor':
                first = proof.get('first_proved_index')
                if type(first) is not int or earlier_proofs.get(first)!=vd:
                    raise ValueError('reused cofactor has no matching earlier proof in this chunk')
            else:
                earlier_proofs[index] = vd
            covered[index]=1
        used.append(saved['evidence_id'])
    remaining()
    return {'status':'proved' if all(covered) else 'unknown','method':'host-authenticated-component-chunks',
            'complete':bool(all(covered)),'planned':len(covered),'proved':sum(covered),
            'controls':cs,'evidence_ids':used,'scope_key':digest(ident),
            'coverage_sha256':hashlib.sha256(covered).hexdigest(),
            'scope':'Complete raw domain required; only local actual-body relation. Source bridge and universal component input/public wiring remain mandatory.'}
