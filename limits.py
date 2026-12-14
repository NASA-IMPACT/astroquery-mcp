"""Response size limits: the one place that defines them and pushes them into queries.

Every tool builds a `Limits` object and hands it to the same two helpers:

  - `row_limit_pushdown()` puts the row limit into the archive query itself (a keyword such as
    `pagesize`/`maxrec`, an attribute such as `ROW_LIMIT`/`NROWS`, or `TOP n` in ADQL/SQL), so
    the archive never sends rows that would be thrown away.
  - `utils.table_utils.table_to_dict()` applies the same `Limits` to whatever came back (rows,
    list-valued cells, long text) and reports what was cut.

To cap something new, add a field to `Limits` and apply it in `table_to_dict()`. To teach the
server a new way an archive spells "at most N rows", extend the tables below.
"""

import inspect
import re
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Callable, Generator

from config import get_config
from models.errors import ErrorCode, MCPError

# Keyword arguments archives use for "return at most N rows"
ROW_LIMIT_KWARGS = ("maxrec", "pagesize", "row_limit")
# Attributes of archive objects with the same meaning (SIMBAD, VizieR, Gaia: ROW_LIMIT; ADS: NROWS)
ROW_LIMIT_ATTRIBUTES = ("ROW_LIMIT", "NROWS")
# Methods that read those attributes; others on the same object (list_tables, ...) ignore them
ROW_LIMIT_ATTRIBUTE_METHOD_RE = re.compile(r"query_|cone_search|get_catalogs")
# Wrappers that forward **kwargs to a method taking a row-limit keyword their own signature hides
FORWARDED_ROW_LIMIT_KWARGS = {
    ("alma", "query_object"): "maxrec",
    ("alma", "query_region"): "maxrec",
}
# Parameters holding ADQL/SQL text, on methods whose name says they run such a query
QUERY_TEXT_PARAMS = ("query", "sql_query", "adql")
QUERY_TEXT_METHOD_RE = re.compile(r"tap|sql|launch_job")

_SELECT_RE = re.compile(r"\s*SELECT\s+(?:(?:ALL|DISTINCT)\s+)?", re.IGNORECASE)
_TOP_RE = re.compile(r"TOP\s", re.IGNORECASE)

_attribute_locks: dict[int, threading.RLock] = {}
_attribute_locks_guard = threading.Lock()


@dataclass(frozen=True)
class Limits:
    """How much of a result is kept. None means no limit for that dimension."""

    max_rows: int | None = None  # rows per table
    max_items: int | None = None  # elements per list-valued cell (authors, citations, arrays)
    max_chars: int | None = None  # characters per text cell

    @classmethod
    def resolve(
        cls,
        max_rows: int | None = None,
        max_items: int | None = None,
        max_chars: int | None = None,
        *,
        defaults: "Limits | None" = None,
    ) -> "Limits":
        """Fill unset values from `defaults` (the server config when not given) and validate."""
        if defaults is None:
            configured = get_config().limits
            defaults = cls(configured.max_rows, configured.max_items, configured.max_chars)
        limits = cls(
            defaults.max_rows if max_rows is None else max_rows,
            defaults.max_items if max_items is None else max_items,
            defaults.max_chars if max_chars is None else max_chars,
        )
        for name, value in asdict(limits).items():
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise MCPError(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=f"{name} must be a whole number of at least 1, got {value!r}",
                    service="limits",
                    recoverable=False,
                    suggestion=f"Pass a positive {name}, or narrow the query",
                )
        return limits

    def to_dict(self) -> dict[str, int | None]:
        return asdict(self)


@dataclass
class RowLimitPushdown:
    """What `row_limit_pushdown()` did. `via` is None when the query could not be limited."""

    via: str | None = None  # "pagesize", "ROW_LIMIT", "TOP", ...
    fetch_rows: int | None = None  # rows asked of the archive (max_rows + 1, to detect truncation)


def _signature_parameters(method: Any) -> dict[str, inspect.Parameter]:
    try:
        return dict(inspect.signature(method).parameters)
    except (TypeError, ValueError):
        return {}


def _row_limit_kwarg(target: Any, module_name: str, method_name: str, method: Callable) -> str | None:
    accepted = _signature_parameters(method)
    for name in ROW_LIMIT_KWARGS:
        if name in accepted:
            return name
    if not any(p.kind is p.VAR_KEYWORD for p in accepted.values()):
        return None
    # Sync wrappers (query_region) pass **kwargs on to their `_async` twin, which names the keyword
    twin = _signature_parameters(getattr(target, f"{method_name}_async", None))
    for name in ROW_LIMIT_KWARGS:
        if name in twin:
            return name
    return FORWARDED_ROW_LIMIT_KWARGS.get((module_name, method_name))


def _row_limit_attribute(target: Any, method_name: str) -> str | None:
    if inspect.isclass(target) or not ROW_LIMIT_ATTRIBUTE_METHOD_RE.match(method_name):
        return None
    for name in ROW_LIMIT_ATTRIBUTES:
        # Looked up statically: some archive properties query a server when read
        if inspect.getattr_static(target, name, None) is not None:
            return name
    return None


def _query_text_param(method_name: str, method: Callable) -> str | None:
    if not QUERY_TEXT_METHOD_RE.search(method_name):
        return None
    accepted = _signature_parameters(method)
    return next((name for name in QUERY_TEXT_PARAMS if name in accepted), None)


def find_row_limit(target: Any, module_name: str, method_name: str, method: Callable) -> tuple[str, str] | None:
    """How a row limit reaches the archive for this method.

    Returns ("kwarg", name), ("query_text", parameter name), ("attribute", name), or None when
    the method has no way to limit rows (the result is then cut after it arrives).
    """
    if name := _row_limit_kwarg(target, module_name, method_name, method):
        return ("kwarg", name)
    if name := _query_text_param(method_name, method):
        return ("query_text", name)
    if name := _row_limit_attribute(target, method_name):
        return ("attribute", name)
    return None


def add_top(query: str, rows: int) -> str:
    """Add `TOP rows` to an ADQL/SQL SELECT that has none; other text is returned unchanged."""
    match = _SELECT_RE.match(query)
    if match is None or _TOP_RE.match(query, match.end()):
        return query
    return f"{query[:match.end()]}TOP {rows} {query[match.end():]}"


@contextmanager
def scoped_attributes(target: Any, **values: Any) -> Generator[None, None, None]:
    """Set attributes on a shared archive object for one call, then put the old values back.

    Calls on the same object wait for each other, so one call's limit never leaks into another.
    """
    with _attribute_locks_guard:
        lock = _attribute_locks.setdefault(id(target), threading.RLock())
    missing = object()
    with lock:
        # Values set on the instance are restored; values inherited from the class are un-set again
        instance_values = getattr(target, "__dict__", {})
        saved = {}
        for name in values:
            is_descriptor = hasattr(inspect.getattr_static(type(target), name, None), "__set__")
            saved[name] = getattr(target, name) if is_descriptor else instance_values.get(name, missing)
        try:
            for name, value in values.items():
                setattr(target, name, value)
            yield
        finally:
            for name, value in saved.items():
                if value is missing:
                    delattr(target, name)
                else:
                    setattr(target, name, value)


def _limit_params(how: str, name: str, params: dict[str, Any], fetch_rows: int) -> RowLimitPushdown:
    """Put the row limit into the call's parameters, unless the caller already set one."""
    if how == "kwarg" and params.get(name) is None:
        params[name] = fetch_rows
        # MAST fetches every page unless a page number is given
        if name == "pagesize" and params.get("page") is None:
            params["page"] = 1
        return RowLimitPushdown(name, fetch_rows)
    if how == "query_text" and isinstance(params.get(name), str):
        limited = add_top(params[name], fetch_rows)
        if limited != params[name]:
            params[name] = limited
            return RowLimitPushdown("TOP", fetch_rows)
    return RowLimitPushdown()


@contextmanager
def row_limit_pushdown(
    target: Any,
    module_name: str,
    method_name: str,
    method: Callable,
    params: dict[str, Any],
    max_rows: int | None,
) -> Generator[RowLimitPushdown, None, None]:
    """Put the row limit into the query for the duration of one call.

    `params` is updated in place. One row more than `max_rows` is requested, so a full answer
    shows that the archive has more. A limit the caller already put in `params` (their own
    `pagesize`, `maxrec`, or `TOP`) is left alone.
    """
    mechanism = None if max_rows is None else find_row_limit(target, module_name, method_name, method)
    if max_rows is None or mechanism is None:
        yield RowLimitPushdown()
        return

    how, name = mechanism
    fetch_rows = max_rows + 1
    if how == "attribute":
        with scoped_attributes(target, **{name: fetch_rows}):
            yield RowLimitPushdown(name, fetch_rows)
        return

    yield _limit_params(how, name, params, fetch_rows)
