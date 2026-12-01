"""Terminal method failures, distinct from retryable infrastructure faults."""


class MethodFailure(RuntimeError):
    """A method exhausted its algorithmic budget without a submission."""


class SimulatorFailure(RuntimeError):
    """The user simulator failed; abort the case instead of returning tool feedback."""
