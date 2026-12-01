"""Registry of available data preparation methods."""

from collections.abc import Callable
from dataclasses import dataclass


def triprep(*args, **kwargs):
    """Load TriPrep lazily."""
    from method.triprep.triprep import triprep as run
    return run(*args, **kwargs)


def validate_triprep_config(config):
    from method.triprep.triprep import validate_config
    return validate_config(config)


@dataclass(frozen=True)
class MethodSpec:
    display_name: str
    run: Callable[..., None]
    validate_config: Callable[[dict], None]


METHODS = {
    "triprep": MethodSpec(
        display_name="TriPrep",
        run=triprep,
        validate_config=validate_triprep_config,
    ),
}
