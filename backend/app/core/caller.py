"""The caller a query surface scopes to: what `engine.views` reads of a signed-in user."""

from typing import Protocol


class Caller(Protocol):
    @property
    def user_id(self) -> str: ...
    @property
    def role(self) -> str: ...
