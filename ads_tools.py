"""Custom ADS query tools optimized for context efficiency.

This module provides specialized ADS query functions that return only
essential fields by default, reducing token usage significantly. The field
list, row count and sort order are sent to ADS, so only what is returned to
the caller is fetched; sizes are capped with the shared `limits.Limits`.
"""

import logging
from typing import Any, Literal

from astropy.table import Table

from limits import Limits, scoped_attributes
from models.errors import MCPError, ErrorCode
from utils.table_utils import table_to_dict

logger = logging.getLogger(__name__)

# Field presets for different use cases
FIELD_PRESETS = {
    "minimal": [
        "bibcode",
        "title",
        "first_author",
        "year",
        "citation_count",
    ],
    "standard": [
        "bibcode",
        "title",
        "first_author",
        "author",  # Full author list
        "year",
        "pubdate",
        "citation_count",
        "doi",
        "pub",  # Journal/publication
        "abstract",
    ],
    "extended": [
        "bibcode",
        "title",
        "first_author",
        "author",
        "year",
        "pubdate",
        "citation_count",
        "doi",
        "pub",
        "volume",
        "page",
        "keyword",
        "abstract",  # Include abstract for extended
    ],
    "full": None,  # Return all fields (default astroquery behavior)
}

# ads_query_compact: short lists of papers, authors and abstracts
COMPACT_LIMITS = Limits(max_rows=10, max_items=10, max_chars=200)
# ads_get_paper: everything about one paper except the list of citing papers
PAPER_FIELDS = [
    "bibcode", "title", "author", "aff", "year", "pubdate", "pub", "volume", "page",
    "doi", "eid", "keyword", "citation_count", "abstract",
]


def fetch_ads(query_string: str, fields: list[str] | None, rows: int, sort: str | None = None) -> Table | None:
    """Run an ADS query that asks for only `fields` and `rows` rows; None when nothing matches.

    Args:
        query_string: ADS query string
        fields: ADS fields to request (None = astroquery's default set)
        rows: Number of papers to request
        sort: ADS sort order (None = astroquery's default)
    """
    from astroquery.nasa_ads import ADS

    settings: dict[str, Any] = {"NROWS": rows}
    if fields is not None:
        settings["ADS_FIELDS"] = fields
    if sort is not None:
        settings["SORT"] = sort
    with scoped_attributes(ADS, **settings):
        try:
            return ADS.query_simple(query_string)
        except RuntimeError as e:
            if "No results" in str(e):
                return None
            raise


def papers_from_table(result: Table | None, limits: Limits, fetch_rows: int | None = None) -> dict[str, Any]:
    """Convert an ADS result table to a list of papers, cut to `limits`.

    Args:
        result: Astropy Table from an ADS query (None = no papers)
        limits: Rows, list fields (authors, citations) and text fields are cut to these
        fetch_rows: Number of rows the query asked ADS for, if it was limited

    Returns:
        Dict with results (list of papers), fields, row_count, total_rows, truncated and, when
        list or text fields were shortened, truncated_columns.
    """
    converted = table_to_dict(result if result is not None else Table(), limits, fetch_rows)
    papers = {
        "results": converted["data"],
        "fields": [column["name"] for column in converted["columns"]],
        "row_count": converted["row_count"],
        "total_rows": converted.get("total_rows", converted["row_count"]),
        "truncated": converted.get("truncated", False),
    }
    if "truncated_columns" in converted:
        papers["truncated_columns"] = converted["truncated_columns"]
    return papers


def query_ads_compact(
    query_string: str,
    fields: Literal["minimal", "standard", "extended", "full"] | list[str] = "standard",
    max_rows: int | None = None,
    sort: str = "citation_count desc",
    max_items: int | None = None,
) -> dict[str, Any]:
    """Query ADS with compact, context-efficient results.

    Args:
        query_string: ADS query string (e.g., "black hole X-ray")
        fields: Field preset name or custom list of fields:
            - "minimal": bibcode, title, first_author, year, citations (5 fields)
            - "standard": + author list, date, DOI, journal, abstract (10 fields)
            - "extended": + volume, page, keywords (13 fields)
            - "full": All fields (may use lots of tokens)
            - Custom list: ["bibcode", "title", "year", ...]
        max_rows: Maximum papers to return (default: 10)
        sort: Sort order (default: "citation_count desc" for most cited first)
        max_items: Maximum elements kept in list fields such as authors (default: 10)

    Returns:
        Dict with results (list of papers), fields, row_count, total_rows (None when ADS has
        more papers than were fetched), truncated and the limits that were applied.
    """
    limits = Limits.resolve(max_rows, max_items, defaults=COMPACT_LIMITS)
    if isinstance(fields, str):
        if fields not in FIELD_PRESETS:
            raise MCPError(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"Invalid field preset: {fields}",
                service="ads_compact",
                recoverable=True,
                suggestion=f"Use one of: {', '.join(FIELD_PRESETS.keys())}",
            )
        field_list = FIELD_PRESETS[fields]
    else:
        field_list = fields

    # One row more than wanted, so a full answer shows that ADS has more
    assert limits.max_rows is not None  # COMPACT_LIMITS always sets it
    fetch_rows = limits.max_rows + 1
    logger.info(f"Querying ADS: '{query_string}' (rows={fetch_rows}, sort={sort})")
    try:
        result = fetch_ads(query_string, field_list, fetch_rows, sort)
    except ImportError as e:
        raise MCPError(
            code=ErrorCode.SERVICE_ERROR,
            message=f"ADS module not available: {e}",
            service="ads_compact",
            recoverable=False,
            suggestion="Install astroquery with ADS support",
        )
    except Exception as e:
        raise MCPError(
            code=ErrorCode.SERVICE_ERROR,
            message=f"ADS query failed: {e}",
            service="ads_compact",
            recoverable=True,
            suggestion="Check query syntax and try again",
            details={"query": query_string, "error": str(e)},
        )

    return {
        "success": True,
        "query": query_string,
        "preset": fields if isinstance(fields, str) else "custom",
        **papers_from_table(result, limits, fetch_rows),
        "limits": limits.to_dict(),
    }


def get_paper_details(
    bibcode: str,
    include_abstract: bool = True,
    include_citations: bool = False,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Get detailed information about a specific paper by bibcode.

    Args:
        bibcode: ADS bibcode (e.g., "2023ApJ...123..456S")
        include_abstract: Include the abstract
        include_citations: Include the bibcodes of citing papers (citation_count is always there)
        max_items: Maximum elements kept in list fields: authors, affiliations, citations
            (None = server default)

    Returns:
        Dict with paper details
    """
    limits = Limits.resolve(max_rows=1, max_items=max_items)
    fields = [f for f in PAPER_FIELDS if include_abstract or f != "abstract"]
    if include_citations:
        fields.append("citation")

    try:
        result = fetch_ads(f"bibcode:{bibcode}", fields, rows=1)
    except Exception as e:
        raise MCPError(
            code=ErrorCode.SERVICE_ERROR,
            message=f"Failed to get paper details: {e}",
            service="ads_details",
            recoverable=True,
            suggestion="Check bibcode format",
            details={"bibcode": bibcode, "error": str(e)},
        )
    if result is None or len(result) == 0:
        return {
            "success": False,
            "error": f"Paper not found: {bibcode}",
        }

    return {
        "success": True,
        "bibcode": bibcode,
        **papers_from_table(result, limits),
        "limits": limits.to_dict(),
    }
