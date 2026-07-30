"""Build reproducible spec/bit-level implementation formal datasets."""

from .builder import (
    DatasetError,
    VerificationMismatch,
    build,
    preflight,
    validate_sample,
)

__all__ = [
    "DatasetError",
    "VerificationMismatch",
    "build",
    "preflight",
    "validate_sample",
]
