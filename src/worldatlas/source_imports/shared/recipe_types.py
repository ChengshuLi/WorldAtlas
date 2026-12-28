"""Define types shared by source-import recipes and SQL contract generation."""

from typing import Annotated

from pydantic import Field, FiniteFloat

from worldatlas.shared.text import NonEmptyText

PositiveFiniteFloat = Annotated[FiniteFloat, Field(gt=0)]

# Mark raw source IDs so the generator can derive database links from the type.
SourceId = Annotated[NonEmptyText, "source-id"]
