"""Arcanus criteria for a scoped, cursor-paged list."""

from operator import getitem
from typing import Annotated, TypeVar, get_args, get_origin

from arcanus import Criteria, Cursor, Expression, Order, TransmuterType
from arcanus.criteria import CriteriaValue, Ordering
from pydantic import AfterValidator, Field, Json
from pydantic.fields import FieldInfo
from typing_extensions import TypeForm

DEFAULT_MESSAGE_PAGE_SIZE = 100

# FastAPI collects both repeated terms and a single JSON array into a list.
Term = TypeVar("Term")
CriteriaGroup = Annotated[
    tuple[Json[Term], ...] | tuple[Json[tuple[Term, ...]]] | None,
    AfterValidator(
        lambda terms: terms[0] if terms and isinstance(terms[0], tuple) else terms
    ),
]


class PagedCriteria[T](Criteria[T]):
    cursor: Cursor[T] | None = Field(
        default=None,
        description="Continue the original query, ignoring new filters, ordering and offset.",
    )
    offset: int | None = Field(
        default=None, ge=0, description="Rows to skip on the first page."
    )
    order_by: tuple[str, ...] | None = Field(
        default=None,
        description="Repeat signed field names in priority order, defaulting to -id.",
    )

    @classmethod
    def __get_generic_model_field_definitions__(
        cls, generic_model: TransmuterType
    ) -> dict[str, tuple[TypeForm, FieldInfo]]:
        fields = super().__get_generic_model_field_definitions__(generic_model)
        for name, (annotation, field) in fields.items():
            # Arcanus generates T | None for filters and tuple[T, ...] | None for groups.
            value_type = get_args(annotation)[0]
            if get_origin(value_type) is tuple:
                query_type = getitem(CriteriaGroup, get_args(value_type)[0])
            else:
                query_type = getitem(Json, value_type) | None
            fields[name] = (query_type, Field(default=None, alias=field.alias))
        return fields

    def orders(self, ordering: type[Ordering[T]]) -> tuple[Order[CriteriaValue], ...]:
        if self.cursor is not None:
            return self.cursor.order_by.orders
        return ordering.model_validate(self.order_by or ("-id",)).orders

    @property
    def filters(self) -> tuple[Expression[bool], ...]:
        if self.cursor is None:
            return self.expressions
        criteria = self.cursor.criteria
        return criteria.expressions if criteria is not None else ()

    @property
    def bookmark(self) -> Expression[bool] | None:
        return self.cursor.bookmark.expression if self.cursor else None

    def next_cursor(
        self,
        cursor_type: type[Cursor[T]],
        last: T | None,
        *,
        order_bys: tuple[Order[CriteriaValue], ...],
        limit: int | None = DEFAULT_MESSAGE_PAGE_SIZE,
    ) -> str:
        bookmark = (
            self.bookmark
            if last is None
            else cursor_type.bookmark_from_item(last, order_bys)
        )
        return str(
            cursor_type.from_expressions(
                expressions=self.filters,
                order_bys=order_bys,
                bookmark=bookmark,
                limit=limit,
            )
        )
