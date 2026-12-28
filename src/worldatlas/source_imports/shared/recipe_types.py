"""Define types shared by source-import recipes and SQL contract generation."""

from typing import Annotated

from pydantic import Field, FiniteFloat

from worldatlas.shared.text import NonEmptyText

PositiveFiniteFloat = Annotated[FiniteFloat, Field(gt=0)]

# Mark raw source IDs so the generator can derive database links from the type.
SourceId = Annotated[NonEmptyText, "source-id"]


def integer_id_pattern(*, signed: bool) -> str:
    """Require one decimal spelling per numeric ID before converting it to int.

    Args:
        signed: Allow negative feature IDs. Drainage groups start at zero.

    Returns:
        A pattern for JSON Schema and Python that rejects aliases like "03".
    """
    sign = "-?" if signed else ""
    return rf"^(0|{sign}[1-9][0-9]*)$"
