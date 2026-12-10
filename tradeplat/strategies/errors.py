class StrategyError(ValueError):
    """Base class for strategy-layer refusals."""


class InvalidSignal(StrategyError):
    pass


class InvalidConfig(StrategyError):
    pass


class RegistryError(StrategyError):
    pass


class InvalidContext(StrategyError):
    pass


class LifecycleError(StrategyError):
    pass


class PayloadError(StrategyError):
    """A stored or received payload is malformed, non-canonical, an unknown version or does not verify."""
