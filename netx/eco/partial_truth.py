"""Finite <=3-variable truth-table completions of sampled care conditions."""
from functools import lru_cache
from .cut_dag import truth_template,_rank


@lru_cache(maxsize=4096)
def completions(k,on,off,maximum=16):
    if type(k) is not int or not 0<=k<=3:raise ValueError('at most three truth variables')
    full=(1<<(1<<k))-1
    if any(type(t) is not int or t<0 or t>full for t in (on,off)) or on&off:raise ValueError('inconsistent truth constraints')
    if type(maximum) is not int or not 1<=maximum<=256:raise ValueError('bounded completion count required')
    tables=[t for t in range(full+1) if t&on==on and not t&off]
    tables.sort(key=lambda t:(_rank(truth_template(t,k)),t))
    return tuple(tables[:maximum]),len(tables)>maximum


def reduce_variables(variables,table):
    variables=list(variables)
    for i in reversed(range(len(variables))):
        n=len(variables);small=0;independent=True
        for v in range(1<<(n-1)):
            index=(v&((1<<i)-1))|((v>>i)<<(i+1));lo=table>>index&1;hi=table>>(index|(1<<i))&1
            if lo!=hi:independent=False;break
            small|=lo<<v
        if independent:del variables[i];table=small
    return tuple(variables),table


def infer(variables,values,care,one,mask,maximum=16):
    """Infer exact allowed tables on these concrete samples, not a proof."""
    variables=tuple(sorted(set(variables)))
    if len(variables)>3 or one&~care or care&~mask:raise ValueError('invalid bounded sampled care')
    zero=care^one;bins=[];on=off=0
    for index in range(1<<len(variables)):
        rows=mask
        for i,n in enumerate(variables):rows &= values[n] if index>>i&1 else values[n]^mask
        bins.append(rows)
        if rows&one:on|=1<<index
        if rows&zero:off|=1<<index
    if on&off:return [],False
    tables,truncated=completions(len(variables),on,off,maximum);result=[];seen=set()
    for table in tables:
        reduced,t=reduce_variables(variables,table);key=reduced,t
        if key in seen:continue
        seen.add(key);signature=0
        for i,rows in enumerate(bins):
            if table>>i&1:signature|=rows
        assert signature&care==one
        result.append({'variables':reduced,'table':t,'signature':signature,'expression':truth_template(t,len(reduced))})
    return result,truncated
