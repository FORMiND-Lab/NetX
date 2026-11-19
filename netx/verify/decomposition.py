"""Untrusted external word cuts, actual instance bodies and universal wiring."""
from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from netx.api.session import Session
from netx.circuit.netlist import Word
from netx.expr.ast import verilog_name
from netx.contracts.decomposition import validate
from netx.domain.identity import digest
from netx.verify.cec import YOSYS,_to_aig,_abc_cec,netlist_to_verilog
from netx.verify.rtl_text import lower_text,_binary,_COMBINATIONAL


def _yosys(script,root,timeout):
    subprocess.run([YOSYS,'-Q','-q','-p',script],cwd=root,capture_output=True,check=True,timeout=timeout)


class Components:
    """Elaborate actual parameter values; specialize selected instance paths.

    All module names sent to Yosys scripts are generated here. Caller names
    only index JSON dictionaries, including escaped cell names containing dots.
    Shared source modules can thus have several independently selected uses.
    """
    def __init__(self,text,entries,timeout):
        self.artifact_sha256=hashlib.sha256(text.encode()).hexdigest()
        self.shared_lowerings=1;self.standalone_lowerings=0;self.cache={};self.bindings={}
        with tempfile.TemporaryDirectory(prefix='netx-decomposition-elaborate-') as directory:
            root=Path(directory);(root/'source.v').write_text(text)
            _yosys('read_verilog -sv source.v; hierarchy -check -top top; proc; write_json design.json',root,timeout)
            actual=json.loads((root/'design.json').read_text())['modules']
        rename={name:'certificate_source_'+str(i) for i,name in enumerate(actual)}
        self.modules={}
        for name,body in actual.items():
            body=copy.deepcopy(body);body.pop('parameter_default_values',None)
            for cell in body['cells'].values():
                if cell['type'] in rename:cell['type']=rename[cell['type']];cell['parameters']={}
            self.modules[rename[name]]=body
        self.root='certificate_top';self.modules[self.root]=copy.deepcopy(self.modules[rename['top']])
        self.paths={():self.root}
        for index,entry in enumerate(entries):
            if 'component' not in entry:continue
            proposal=entry['component'];path=proposal['instance_path'];parent=self.root
            for depth,name in enumerate(path):
                body=self.modules[parent];cell=body['cells'].get(name)
                if cell is None or cell['type'] not in self.modules:raise ValueError('component path is not an elaborated module instance')
                prefix=tuple(path[:depth+1])
                if prefix not in self.paths:
                    new='certificate_instance_'+str(len(self.paths))
                    self.modules[new]=copy.deepcopy(self.modules[cell['type']]);self.paths[prefix]=new;cell['type']=new
                parent=self.paths[prefix]
            self.bindings[entry['name']]={'module':parent,'output':proposal['output'],
                                         'inputs':dict(proposal['inputs']),'instance_path':list(path)}

    def module(self,text,module,timeout):
        if hashlib.sha256(text.encode()).hexdigest()!=self.artifact_sha256:raise ValueError('component source changed')
        if module not in self.cache:
            body=self.modules[module]
            if any(c['type'] in self.modules for c in body['cells'].values()):
                with tempfile.TemporaryDirectory(prefix='netx-decomposition-component-') as directory:
                    root=Path(directory);(root/'source.json').write_text(json.dumps({'modules':self.modules}))
                    _yosys(f'read_json source.json; hierarchy -check -top {module}; flatten -noscopeinfo; check -assert; write_json flat.json',root,timeout)
                    body=json.loads((root/'flat.json').read_text())['modules'][module]
                self.standalone_lowerings+=1
            _binary({'modules':{module:body}},_COMBINATIONAL)
            self.cache[module]=body
        return self.cache[module]

    def to_aig(self,text,module,path,timeout):
        body=self.module(text,module,timeout)
        with tempfile.TemporaryDirectory(prefix='netx-decomposition-aig-') as directory:
            source=Path(directory)/'component.json';source.write_text(json.dumps({'modules':{module:body}}))
            _to_aig(str(source),str(path),module,timeout,source_format='json')

    def abstract(self,root,modules,timeout):
        (root/'specialized.json').write_text(json.dumps({'modules':self.modules}))
        _yosys(f'read_json specialized.json; hierarchy -check -top {self.root}; blackbox '+
               ' '.join(sorted(modules))+f'; flatten -noscopeinfo; check -assert; scc -expect 0; write_json abstracted.json',root,timeout)
        return json.loads((root/'abstracted.json').read_text())['modules'][self.root]


def _bridge_aiger(netlist, root, stem, remaining):
    from netx.verify.sca import write_aag

    outputs = [bit for word in netlist.out_words for bit in word.bits]
    source = root / (stem + '.aag')
    write_aag(netlist, netlist.in_words, Word('bridge_outputs', outputs, False), 0, source)
    with source.open('a') as stream:
        for i in range(sum(word.width for word in netlist.in_words)):
            stream.write(f'i{i} bound_input_{i:06d}\n')
        for i in range(len(outputs)):
            stream.write(f'o{i} bound_output_{i:06d}\n')
    # Import the ordered AIG directly. No Verilog elaboration or technology
    # mapping is needed to change the AIGER container from ASCII to binary.
    _yosys(f'read_aiger {stem}.aag; write_aiger -symbols {stem}.aig', root, remaining())


def original_bridge(canonical,raw,root,timeout,*,direct_aig=False):
    """Full-output CEC bridges the named canonical bit graph to raw Yosys input.

    Internal cut names remain canonical graph identities. Neither an internal
    name coincidence nor the canonical parser itself is a raw-source proof.
    Both emitters use the same explicit original public word order/names.
    """
    public=canonical.in_words+canonical.out_words
    encoded=[verilog_name(w.name) for w in public]
    if len(encoded)!=len(set(encoded)):raise ValueError('original public port encoding collision')
    interface=lambda nl:{(w.name,w.width,w.is_input) for w in nl.in_words+nl.out_words}
    if interface(canonical)!=interface(raw):raise ValueError('canonical/raw public interface disagreement')
    raw=copy.copy(raw);inputs={w.name:w for w in raw.in_words};outputs={w.name:w for w in raw.out_words}
    raw.in_words=[inputs[w.name] for w in canonical.in_words];raw.out_words=[outputs[w.name] for w in canonical.out_words]
    deadline=time.monotonic()+timeout

    def remaining():
        left=deadline-time.monotonic()
        if left<=0:
            raise TimeoutError('original-source bridge deadline')
        return left

    for name,nl in [('canonical',canonical),('raw',raw)]:
        if direct_aig:
            _bridge_aiger(nl,root,name,remaining)
        else:
            (root/(name+'.v')).write_text(netlist_to_verilog(nl,nl.out_words,'top'))
            _to_aig(str(root/(name+'.v')),str(root/(name+'.aig')),'top',timeout)
    status,detail=_abc_cec(str(root/'canonical.aig'),str(root/'raw.aig'),remaining() if direct_aig else timeout)
    return {'status':{'equiv':'proved','cex':'refuted'}.get(status,'unknown'),
            'method':'independent-source-vs-canonical-bit-graph-cec','detail':detail[-2000:],
            'encoding':'ordered AIGER' if direct_aig else 'Verilog remapping',
            'canonical_aig_sha256':hashlib.sha256((root/'canonical.aig').read_bytes()).hexdigest(),
            'raw_aig_sha256':hashlib.sha256((root/'raw.aig').read_bytes()).hexdigest()}


def verify(session,text,proposal,raw_original,timeout=30.):
    report={'status':'unknown','method':'external-decomposition-compositional-certificate',
            'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'outputs':[],
            'definition_policy':'untrusted canonical word cuts; fresh source replay, actual instance bodies and universal wiring; raw-source whole-output bridge'}
    try:
        validate(proposal);report['proposal_digest']=digest(proposal)
        fresh=Session(session.path,session.seed);fresh.fold_path=None
        if fresh.states or session.focus_spec:raise ValueError('requires original combinational source')
        with tempfile.TemporaryDirectory(prefix='netx-decomposition-') as directory:
            root=Path(directory)
            # Before local proofs, require the complete actual candidate to be
            # closed, acyclic and two-state (including state before optimization).
            candidate=lower_text(text,root/'candidate.aig',timeout)
            interface=lambda nl:{(w.name,w.width,w.is_input) for w in nl.in_words+nl.out_words}
            if interface(candidate)!=interface(raw_original):
                return dict(report,status='refuted',reason='actual candidate public interface mismatch')
            bridge=original_bridge(fresh.base,raw_original,root,timeout);report['original_bridge']=bridge
            if bridge['status']!='proved':raise ValueError('canonical/raw original bridge did not prove')
            frontend=Components(text,proposal['entries'],timeout)
            fresh.words={};fresh.entries={};fresh.solved={};fresh.proof_links={}
            for entry in proposal['entries']:
                fresh.entries[entry['name']]={k:v for k,v in entry.items() if k not in ('name','component')}
            from netx.verify.compositional import verify as compose_verify
            local=compose_verify(fresh,text,timeout,component_bindings=frontend.bindings,
                                 frontend=frontend,composition_loader=frontend.abstract)
            report['compositional_attempt']=local;report['outputs']=local['outputs']
            report['instance_bindings']=frontend.bindings
            if local['status']=='proved':report['status']='proved'
            else:report['reason']=local.get('reason','decomposition did not prove')
    except (ValueError,KeyError,TypeError,RecursionError,OSError,subprocess.SubprocessError) as exc:
        report['reason']=f'{type(exc).__name__}: {exc}'[:2000]
    return report
