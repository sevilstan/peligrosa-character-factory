"""One exception family so the CLI can print a clean message instead of a traceback."""


class FactoryError(Exception):
    """A problem the operator can fix (bad input, bad config, a refused action)."""


class ValidationError(FactoryError):
    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("\n".join(f"- {p}" for p in self.problems))


class ConfigError(FactoryError):
    pass


class Declined(FactoryError):
    """The operator answered 'no' to a confirmation."""


class NeedsRebuild(FactoryError):
    """The bot container does not see the files we wrote (not mounted)."""
