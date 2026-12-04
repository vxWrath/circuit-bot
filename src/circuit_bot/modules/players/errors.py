"""The replies for the failures only this module can explain."""

from typing import TYPE_CHECKING, Any

import asyncpg

from ...core.bluerobot.formatter import ErrorFormatter, format_fail
from ...core.exception import CircuitException

if TYPE_CHECKING:
    from ...core.bluerobot import Interaction

__all__ = (
    "PlayerLinkError",
    "PlayerUniqueViolationFormatter",
    "RenameRolledBack",
    "RobloxAccountTaken",
    "UnknownRobloxUser",
)


class PlayerLinkError(CircuitException):
    """A forced link the service refused, with the refusal as the message."""


class UnknownRobloxUser(PlayerLinkError):
    """The Roblox account the command named doesn't exist."""

    def __init__(self, roblox_id: int) -> None:
        super().__init__(f"No Roblox user exists with id `{roblox_id}`.")
        self.roblox_id = roblox_id


class RobloxAccountTaken(PlayerLinkError):
    """The Roblox account is already linked to another player."""

    def __init__(self, owner_snowflake: int) -> None:
        super().__init__(f"The Roblox account is already linked to player `{owner_snowflake}`.")
        self.owner_snowflake = owner_snowflake


class RenameRolledBack(PlayerLinkError):
    """The nickname write failed and the link was rolled back - the message is Discord's."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))


class PlayerUniqueViolationFormatter(ErrorFormatter):
    """The reply for a link write that lost a race over the unique constraint.

    The reply comes from the constraint's name, so an unknown constraint
    stays unhandled and reported rather than guessed at.  The race is also
    posted to the error webhook - two writers slipped past the service's
    own checks.
    """

    report = True

    def format(self, _: "Interaction", error: Exception) -> str | None:
        if not isinstance(error, asyncpg.UniqueViolationError):
            return None

        as_dict: dict[str, Any] = error.as_dict()

        if as_dict["constraint_name"] == "players_roblox_id_key":
            return format_fail("That Roblox account is already linked to another Discord account.")

        return None
