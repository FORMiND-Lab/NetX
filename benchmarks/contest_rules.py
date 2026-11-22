"""Contest profiles and a strict scalar-primitive ECO2021 cost audit.

Sources are the problem/Q&A PDFs linked from the official contest pages.
This is an independent implementation of the published rule, not the official
checker executable. Functional equivalence is a separate prerequisite.
"""
from __future__ import annotations
import re

PROFILES={
    'reverse':{'contest':'ICCAD2022-A','seconds':28800,'platform':'Linux','parallel_computation':False,
               'gpu_inference':False,'minimum_reduction':0.7,
               'source':'https://drive.google.com/file/d/1ekiGoxdkFOyd_NDKRZKdj99foT7Q7aUt/view'},
    'eco2021':{'contest':'ICCAD2021-A','seconds':3600,'platform':'Linux','parallel_computation':False,
               'source':'https://drive.google.com/file/d/1TnLgtNXpMiZfAbxwWvJv3TIiP-d6PZho/view'},
    'eco2017':{'contest':'ICCAD2017-A','seconds':1800,'platform':'Linux','parallel_computation':False,
               'source':'https://github.com/ispras/hdl-benchmarks/tree/10c3fb51d0810ce862659211862660dcc270a6af/iccad-2017'},
    # Held-out, non-contest reverse-engineering suite with the same task rules.
    'epfl':{'contest':'EPFL combinational benchmarks (held-out)','seconds':3600,'platform':'Linux',
            'parallel_computation':False,'gpu_inference':False,'minimum_reduction':0.7,
            'source':'https://github.com/lsils/benchmarks/tree/82d8cc6910419298e713a46644ed59fd3df53038'},
}
REVERSE_SUITES=('reverse','epfl')
from netx.domain.patch_cost import eco_patch_cost
