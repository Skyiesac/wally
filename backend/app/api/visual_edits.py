from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

WidgetId = Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]
DropIndex = Annotated[int, Field(ge=0, le=20000)]


class PropertyEdit(BaseModel):
    operation: Literal["property"]
    widget: WidgetId
    property: str = Field(max_length=60)
    value: str = Field(max_length=10000)


class AssetEdit(BaseModel):
    operation: Literal["asset"]
    widget: WidgetId
    asset_id: UUID


class ResizeEdit(BaseModel):
    operation: Literal["resize"]
    widget: WidgetId
    width: str = Field(max_length=24)
    height: str = Field(max_length=24)


class MoveEdit(BaseModel):
    operation: Literal["move"]
    widget: WidgetId
    target: WidgetId
    index: DropIndex


class InsertEdit(BaseModel):
    operation: Literal["insert"]
    component: str = Field(max_length=32)
    target: WidgetId
    index: DropIndex


class ItemEdit(BaseModel):
    operation: Literal["delete", "duplicate"]
    widget: WidgetId


VisualEdit = Annotated[
    PropertyEdit | AssetEdit | ResizeEdit | MoveEdit | InsertEdit | ItemEdit,
    Field(discriminator="operation"),
]
