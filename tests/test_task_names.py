import pytest
from pydantic import ValidationError

from netx.contracts.models import OpenTarget, canonical_task


@pytest.mark.parametrize('given,expected', [('reverse', 'reverse'), ('eco', 'eco'), ('eco-weighted', 'eco-weighted'),
                                            ('eco2021', 'eco'), ('eco2017', 'eco-weighted')])
def test_open_target_uses_generic_task_names(given, expected):
    assert OpenTarget(path='x.v', task=given).task == expected
    assert canonical_task(given) == expected


def test_unknown_task_is_rejected():
    with pytest.raises(ValidationError):
        OpenTarget(path='x.v', task='iccad')


def test_engine_compatibility_module_is_the_functional_engine():
    import netx.eco.functional as functional
    import netx.eco.iccad21 as legacy
    assert legacy is functional
