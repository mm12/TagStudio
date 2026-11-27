# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations


import re
from typing import TYPE_CHECKING, override

import structlog
from datetime import datetime as _dt, timedelta as _timedelta

from sqlalchemy import ColumnElement, and_, distinct, false, func, literal, or_, select, true
from sqlalchemy.orm import Session
from sqlalchemy.sql.operators import ilike_op

from tagstudio.core.library.alchemy.constants import TAG_CHILDREN_ID_QUERY
from tagstudio.core.library.alchemy.fields import DatetimeField, TextField
from tagstudio.core.library.alchemy.joins import TagEntry
from tagstudio.core.library.alchemy.models import Entry, Tag, TagAlias
from tagstudio.core.media_types import MediaTypeGroup, MediaTypes
from tagstudio.core.query_lang.ast import (
    AST,
    ANDList,
    BaseVisitor,
    Constraint,
    ConstraintType,
    Not,
    ORList,
    Property,
)
from tagstudio.core.query_lang.file_groups import SEARCH

# Only import for type checking/autocompletion, will not be imported at runtime.
if TYPE_CHECKING:
    from tagstudio.core.library.alchemy.library import Library
else:
    Library = None  # don't import library because of circular imports

logger = structlog.get_logger(__name__)

_DATE_DURATION_PATTERN = re.compile(r"^(?P<amount>\d+)\s*(?P<unit>[a-zA-Z]+)$")
_FIELD_SELECTOR_PATTERN = re.compile(r"^(?P<field>.+?)(?:#(?P<index>[1-9]\d*))?$")
_DATE_DURATION_UNITS_TO_DAYS: dict[str, int] = {
    "d": 1,
    "day": 1,
    "days": 1,
    "w": 7,
    "week": 7,
    "weeks": 7,
    "m": 30,
    "month": 30,
    "months": 30,
    "y": 365,
    "year": 365,
    "years": 365,
}
_DATE_DURATION_UNITS_TO_HOURS: dict[str, int] = {
    "h": 1,
    "hour": 1,
    "hours": 1,
}


class SQLBoolExpressionBuilder(BaseVisitor[ColumnElement[bool]]):
    def __init__(self, lib: Library) -> None:
        super().__init__()
        self.lib = lib

    @override
    def visit_or_list(self, node: ORList) -> ColumnElement[bool]:
        tag_ids, bool_expressions = self.__separate_tags(node.elements, only_single=False)
        if len(tag_ids) > 0:
            bool_expressions.append(self.__entry_has_any_tags(tag_ids))
        return or_(*bool_expressions)

    @override
    def visit_and_list(self, node: ANDList) -> ColumnElement[bool]:
        tag_ids, bool_expressions = self.__separate_tags(node.terms, only_single=True)
        if len(tag_ids) > 0:
            bool_expressions.append(self.__entry_has_all_tags(tag_ids))
        return and_(*bool_expressions)

    @override
    def visit_constraint(self, node: Constraint) -> ColumnElement[bool]:
        """Returns a Boolean Expression that is true, if the Entry satisfies the constraint."""
        if len(node.properties) != 0 and node.type != ConstraintType.Field:
            raise NotImplementedError("Properties are not implemented yet")  # TODO TSQLANG

        if node.type == ConstraintType.Tag:
            return self.__entry_has_any_tags(self.__get_tag_ids(node.value))
        elif node.type == ConstraintType.TagID:
            return self.__entry_has_any_tags([int(node.value)])
        elif node.type == ConstraintType.Path:
            path_value = node.value
            ilike = False
            glob = False
            regex = False

            # Smartcase check
            if path_value == path_value.lower():
                ilike = True
            if path_value.startswith("*") or path_value.endswith("*"):
                glob = True
            if len(path_value) >= 2 and path_value.startswith("/") and path_value.endswith("/"):
                regex = True

            if regex:
                regex_pattern = path_value[1:-1]
                # search using raw regex
                try:
                    re.compile(regex_pattern)
                    logger.info("ConstraintType.Path", ilike=False, glob=False, re=regex_pattern)
                    return Entry.path.regexp_match(regex_pattern)
                except re.error as exc:
                    logger.error(
                        "Invalid regex in path constraint; falling back to substring match",
                        pattern=regex_pattern,
                        error=str(exc),
                    )
                    return ilike_op(Entry.path, f"%{regex_pattern}%")
            elif ilike and glob:
                logger.info("ConstraintType.Path", ilike=True, glob=True)
                return func.lower(Entry.path).op("GLOB")(f"{path_value.lower()}")
            elif ilike:
                logger.info("ConstraintType.Path", ilike=True, glob=False)
                return ilike_op(Entry.path, f"%{path_value}%")
            elif glob:
                logger.info("ConstraintType.Path", ilike=False, glob=True)
                return Entry.path.op("GLOB")(path_value)
            else:
                logger.info(
                    "ConstraintType.Path", ilike=False, glob=False, re=re.escape(path_value)
                )
                return Entry.path.regexp_match(re.escape(path_value))
        elif node.type == ConstraintType.MediaType:
            key = (
                MediaTypes.get_group_key_from_name(
                    node.value, case_sensitive=False, ignore_whitespace=True
                )
                or node.value
            )

            media_type: MediaTypeGroup | None = getattr(MediaTypes, key, None)
            extensions: set[str] = (
                media_type.context_sets.get(SEARCH, set()) if media_type else set()
            )
            return self._entry_has_any_ext(extensions)

        elif node.type == ConstraintType.FileType:
            # NOTE: The MediaTypes system includes the leading dot (if any), and this search system
            # should take in either variant.
            ext = f".{node.value.removeprefix('.').lower()}"
            extensions = MediaTypes.get_equivalent_exts(ext).copy()
            for compound_ext in MediaTypes.get_compound_exts(ext):
                extensions |= MediaTypes.get_equivalent_exts(compound_ext)
            return self._entry_has_any_ext(extensions)
        elif node.type == ConstraintType.Special:
            if node.value.lower() == "untagged":
                return ~Entry.id.in_(select(Entry.id).join(TagEntry))
            elif node.value.lower() in ["empty_fields", "no_fields"]:
                has_text = select(TextField.entry_id).distinct()
                has_datetime = select(DatetimeField.entry_id).distinct()
                return and_(
                    ~Entry.id.in_(has_text),
                    ~Entry.id.in_(has_datetime),
                )
        elif node.type == ConstraintType.Date:
            v = node.value.strip()
            low_v = v.lower()
            now = _dt.now()

            # Special keywords
            if low_v == "today":
                start = _dt(now.year, now.month, now.day)
                return Entry.date_added >= start

            if low_v == "yesterday":
                start = _dt(now.year, now.month, now.day) - _timedelta(days=1)
                end = _dt(now.year, now.month, now.day)
                return and_(Entry.date_added >= start, Entry.date_added < end)

            if low_v in ("day", "1d"):
                return Entry.date_added >= (now - _timedelta(days=1))

            if low_v in ("week", "7d", "7days"):
                return Entry.date_added >= (now - _timedelta(days=7))

            if low_v in ("month", "30d"):
                return Entry.date_added >= (now - _timedelta(days=30))

            if low_v in ("year", "365d"):
                return Entry.date_added >= (now - _timedelta(days=365))

            # Generic relative durations, e.g. 2d, 2 days, 3w, 1month, 12h
            if low_v in _DATE_DURATION_UNITS_TO_DAYS:
                return Entry.date_added >= (now - _timedelta(days=_DATE_DURATION_UNITS_TO_DAYS[low_v]))

            duration_match = _DATE_DURATION_PATTERN.fullmatch(low_v)
            if duration_match is not None:
                amount = int(duration_match.group("amount"))
                unit = duration_match.group("unit").lower()
                if unit in _DATE_DURATION_UNITS_TO_HOURS:
                    return Entry.date_added >= (
                        now - _timedelta(hours=amount * _DATE_DURATION_UNITS_TO_HOURS[unit])
                    )
                if unit in _DATE_DURATION_UNITS_TO_DAYS:
                    return Entry.date_added >= (
                        now - _timedelta(days=amount * _DATE_DURATION_UNITS_TO_DAYS[unit])
                    )

            # Comparison operators and ISO dates
            op: str | None = None
            date_str = v
            if v.startswith(">=") or v.startswith("<="):
                op = v[:2]
                date_str = v[2:].strip()
            elif v.startswith(">") or v.startswith("<"):
                op = v[0]
                date_str = v[1:].strip()

            try:
                parsed = _dt.fromisoformat(date_str)
                if op is None:
                    start = _dt(parsed.year, parsed.month, parsed.day)
                    end = start + _timedelta(days=1)
                    return and_(Entry.date_added >= start, Entry.date_added < end)
                elif op == ">":
                    return Entry.date_added > parsed
                elif op == "<":
                    return Entry.date_added < parsed
                elif op == ">=":
                    return Entry.date_added >= parsed
                elif op == "<=":
                    return Entry.date_added <= parsed
            except Exception:
                pass

            return ilike_op(func.coalesce(Entry.date_added, ""), f"%{node.value}%")
        elif node.type == ConstraintType.Order:
            # Order constraints affect result sorting, not filtering.
            return true()
        elif node.type == ConstraintType.Field:
            field_spec = node.value.strip()
            field_name_raw, search_term = self.__split_field_search_spec(field_spec)
            field_name, field_occurrence_index = self.__parse_field_selector(field_name_raw)

            field_name_lower = field_name.strip().lower()
            field_name_under = field_name_lower.replace(" ", "_")

            if field_occurrence_index is not None:
                ranked_text = (
                    select(
                        TextField.entry_id.label("entry_id"),
                        TextField.value.label("value"),
                        func.row_number()
                        .over(
                            partition_by=(TextField.entry_id, TextField.name),
                            order_by=TextField.id.asc(),
                        )
                        .label("row_num"),
                    )
                    .where(
                        or_(
                            func.lower(TextField.name) == field_name_lower,
                            func.lower(func.replace(TextField.name, " ", "_")) == field_name_under,
                        )
                    )
                    .subquery()
                )

                ranked_datetime = (
                    select(
                        DatetimeField.entry_id.label("entry_id"),
                        DatetimeField.value.label("value"),
                        func.row_number()
                        .over(
                            partition_by=(DatetimeField.entry_id, DatetimeField.name),
                            order_by=DatetimeField.id.asc(),
                        )
                        .label("row_num"),
                    )
                    .where(
                        or_(
                            func.lower(DatetimeField.name) == field_name_lower,
                            func.lower(func.replace(DatetimeField.name, " ", "_")) == field_name_under,
                        )
                    )
                    .subquery()
                )

                text_stmt = select(ranked_text.c.entry_id).where(
                    ranked_text.c.row_num == field_occurrence_index,
                    self.__string_match_expression(ranked_text.c.value, search_term),
                )
                datetime_stmt = select(ranked_datetime.c.entry_id).where(
                    ranked_datetime.c.row_num == field_occurrence_index,
                    self.__string_match_expression(ranked_datetime.c.value, search_term),
                )
                return Entry.id.in_(text_stmt.union(datetime_stmt))

            text_stmt = select(TextField.entry_id).where(
                or_(
                    func.lower(TextField.name) == field_name_lower,
                    func.lower(func.replace(TextField.name, " ", "_")) == field_name_under,
                ),
                self.__string_match_expression(TextField.value, search_term),
            )
            datetime_stmt = select(DatetimeField.entry_id).where(
                or_(
                    func.lower(DatetimeField.name) == field_name_lower,
                    func.lower(func.replace(DatetimeField.name, " ", "_")) == field_name_under,
                ),
                self.__string_match_expression(DatetimeField.value, search_term),
            )
            return Entry.id.in_(text_stmt.union(datetime_stmt))

        # raise exception if Constraint stays unhandled
        raise NotImplementedError("This type of constraint is not implemented yet")

    @override
    def visit_property(self, node: Property) -> ColumnElement[bool]:
        raise NotImplementedError("This should never be reached!")

    @override
    def visit_not(self, node: Not) -> ColumnElement[bool]:
        return ~self.visit(node.child)

    def _entry_has_any_ext(self, extensions: set[str]) -> ColumnElement[bool]:
        """Returns a Boolean Expression that is true if the Entry has any of the extensions."""
        # NOTE: Entries only store their last suffix (lowercase and without a leading dot), so
        # compound extensions also match the end of the path.
        suffixes: set[str] = set()
        last_suffixes_by_prefix: dict[str, set[str]] = {}
        for ext in extensions:
            prefix, _, last_suffix = ext.rpartition(".")
            if prefix:
                last_suffixes_by_prefix.setdefault(prefix, set()).add(last_suffix)
            else:
                suffixes.add(last_suffix)

        return or_(
            Entry.suffix.in_(suffixes),
            *[
                and_(
                    Entry.suffix.in_(last_suffixes),
                    Entry.path.like(literal(f"%{prefix}.") + Entry.suffix),
                )
                for prefix, last_suffixes in last_suffixes_by_prefix.items()
            ],
        )

    def __get_tag_ids(self, tag_name: str, include_children: bool = True) -> list[int]:
        """Given a tag name find the ids of all tags that this name could refer to."""
        with Session(self.lib.engine) as session:
            tag_ids = list(
                session.scalars(
                    select(Tag.id)
                    .where(or_(Tag.name.ilike(tag_name), Tag.shorthand.ilike(tag_name)))
                    .union(select(TagAlias.tag_id).where(TagAlias.name.ilike(tag_name)))
                )
            )
            if len(tag_ids) > 1:
                logger.debug(
                    f'Tag Constraint "{tag_name}" is ambiguous, {len(tag_ids)} matching tags found',
                    tag_ids=tag_ids,
                    include_children=include_children,
                )
            if not include_children:
                return tag_ids
            outp: list[int] = []
            for tag_id in tag_ids:
                outp.extend(list(session.scalars(TAG_CHILDREN_ID_QUERY, {"tag_id": tag_id})))
            return outp

    def __separate_tags(
        self, terms: list[AST], only_single: bool = True
    ) -> tuple[list[int], list[ColumnElement[bool]]]:
        tag_ids: set[int] = set()
        bool_expressions: list[ColumnElement[bool]] = []

        for term in terms:
            if isinstance(term, Constraint) and len(term.properties) == 0:
                match term.type:
                    case ConstraintType.TagID:
                        try:
                            tag_ids.add(int(term.value))
                        except ValueError:
                            logger.error(
                                "[SQLBoolExpressionBuilder] Could not cast value to an int Tag ID",
                                value=term.value,
                            )
                        continue
                    case ConstraintType.Tag:
                        ids = self.__get_tag_ids(term.value)
                        if len(ids) == 0:
                            bool_expressions.append(false())
                            continue
                        if not only_single:
                            tag_ids.update(ids)
                            continue
                        elif len(ids) == 1:
                            tag_ids.add(ids[0])
                            continue
                    case ConstraintType.FileType:
                        pass
                    case ConstraintType.MediaType:
                        pass
                    case ConstraintType.Path:
                        pass
                    case ConstraintType.Special | ConstraintType.Date | ConstraintType.Order | ConstraintType.Field:
                        pass
                    case _:
                        raise NotImplementedError(f"Unhandled constraint: '{term.type}'")

            bool_expressions.append(self.visit(term))
        return list(tag_ids), bool_expressions

    def __entry_has_all_tags(self, tag_ids: list[int]) -> ColumnElement[bool]:
        """Returns Binary Expression that is true if the Entry has all provided tag ids."""
        # Relational Division Query
        return Entry.id.in_(
            select(TagEntry.entry_id)
            .where(TagEntry.tag_id.in_(tag_ids))
            .group_by(TagEntry.entry_id)
            .having(func.count(distinct(TagEntry.tag_id)) == len(tag_ids))
        )

    def __entry_has_any_tags(self, tag_ids: list[int]) -> ColumnElement[bool]:
        """Returns Binary Expression that is true if the Entry has any of the provided tag ids."""
        return Entry.id.in_(
            select(TagEntry.entry_id).where(TagEntry.tag_id.in_(tag_ids)).distinct()
        )

    def __split_field_search_spec(self, value: str) -> tuple[str, str]:
        if "=" in value:
            field_name, search_term = value.split("=", 1)
            return field_name.strip(), search_term.strip()

        if ":" in value:
            field_name, search_term = value.split(":", 1)
            return field_name.strip(), search_term.strip()

        # `field:"name"` means "any non-empty value for this field".
        return value.strip(), "*"

    def __parse_field_selector(self, value: str) -> tuple[str, int | None]:
        match = _FIELD_SELECTOR_PATTERN.fullmatch(value.strip())
        if match is None:
            return value.strip(), None

        field_name = (match.group("field") or "").strip()
        index_text = match.group("index")
        return field_name, int(index_text) if index_text is not None else None

    def __string_match_expression(self, value_column: ColumnElement, search_term: str) -> ColumnElement[bool]:  # type: ignore
        normalized = search_term.strip()

        if normalized == "*":
            return and_(value_column.is_not(None), func.trim(value_column) != "")

        if "*" in normalized or "?" in normalized:
            if normalized == normalized.lower():
                return func.lower(value_column).op("GLOB")(normalized.lower())
            return value_column.op("GLOB")(normalized)

        return ilike_op(value_column, f"%{normalized}%")
