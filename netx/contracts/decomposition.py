"""Untrusted, portable word/component proposals; no proof labels or file paths."""
from jsonschema import Draft202012Validator,ValidationError
from netx.domain.identity import canonical

MAX_COMPONENT_CONTEXTS = 1 << 14

NAME={'type':'string','minLength':1,'maxLength':256}
NAMES={'type':'array','items':NAME,'maxItems':512,'uniqueItems':True}
GROUP={'type':'object','properties':{'name':NAME,'group':dict(NAMES,minItems=1,maxItems=4096)},
       'required':['name','group'],'additionalProperties':False}
WORD={'type':'object','properties':{
    'name':NAME,'bits':{'type':'array','items':NAME,'minItems':1,'maxItems':4096,'uniqueItems':True},
    'expr':{'type':'string','minLength':1,'maxLength':65536},'signed':NAMES,'context':NAMES,
    'bound_context':dict(NAMES,minItems=1),
    'component':{'type':'object','properties':{
        'instance_path':{'type':'array','items':NAME,'minItems':1,'maxItems':32},
        'output':NAME,'inputs':{'type':'object','propertyNames':NAME,'additionalProperties':NAME,'maxProperties':512}},
        'required':['instance_path','output','inputs'],'additionalProperties':False}},
    'required':['name','bits','expr','component'],'additionalProperties':False}
SCHEMA={'type':'object','properties':{'schema':{'const':'netx.decomposition.v1'},
    'entries':{'type':'array','items':{'oneOf':[GROUP,WORD]},'minItems':1,'maxItems':512}},
    'required':['schema','entries'],'additionalProperties':False}


def validate(value):
    try:Draft202012Validator(SCHEMA).validate(value)
    except ValidationError as exc:raise ValueError('invalid decomposition schema: '+exc.message[:500]) from exc
    if len(canonical(value).encode())>1_000_000:raise ValueError('decomposition exceeds1MB')
    names=[e['name'] for e in value['entries']]
    if len(set(names))!=len(names):raise ValueError('duplicate decomposition word name')
    paths=[tuple(e['component']['instance_path']) for e in value['entries'] if 'component' in e]
    if not paths:raise ValueError('decomposition has no replacement component')
    for i,path in enumerate(paths):
        if any(path[:min(len(path),len(other))]==other[:min(len(path),len(other))] for other in paths[:i]):
            raise ValueError('component instance paths must be distinct and nonoverlapping')
    return value
