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
}
from netx.domain.patch_cost import eco_patch_cost
