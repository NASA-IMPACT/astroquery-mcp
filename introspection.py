"""Introspect astroquery modules and generate MCP tools dynamically."""

import inspect
import importlib
import logging
import re
from typing import Any, Callable, get_type_hints
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Astroquery modules to expose
ASTROQUERY_MODULES = {
    "simbad": "astroquery.simbad.Simbad",
    "ned": "astroquery.ipac.ned.Ned",
    "vizier": "astroquery.vizier.Vizier",
    "ads": "astroquery.nasa_ads.ADS",
    "mast": "astroquery.mast.Observations",
    "mast_catalogs": "astroquery.mast.Catalogs",
    "heasarc": "astroquery.heasarc.Heasarc",
    "irsa": "astroquery.ipac.irsa.Irsa",
    "nea": "astroquery.ipac.nexsci.nasa_exoplanet_archive.NasaExoplanetArchive",
    "gaia": "astroquery.gaia.Gaia",
    "sdss": "astroquery.sdss.SDSS",
    "alma": "astroquery.alma.Alma",
    "esa_hubble": "astroquery.esa.hubble.ESAHubble",
    "esa_jwst": "astroquery.esa.jwst.Jwst",
    "xmm_newton": "astroquery.esa.xmm_newton.XMMNewton",
    # Astropy coordinates (commonly used with astroquery)
    "coordinates": "astropy.coordinates.SkyCoord",
}

# Methods to skip (internal/private)
SKIP_METHODS = {
    "__init__", "__class__", "__repr__", "__str__",
    "_request", "_parse_result", "_args_to_payload",
}

# Special methods to always include (authentication, help, etc.)
ALWAYS_INCLUDE_METHODS = {
    "login", "logout", "login_gui", "authenticated", "auth",
    "help", "help_tap",
}

# Methods that are typically useful query methods
QUERY_METHOD_PREFIXES = (
    # Core query methods
    "query_", "get_", "list_", "search_", "download_",
    "fetch_", "resolve_", "cone_search", "locate_",

    # Configuration & cache management (10 modules)
    "clear_", "reset_",

    # GAIA TAP/async workflows
    "launch_", "load_", "save_", "upload_",

    # Advanced analysis & filtering
    "cross_", "filter_",

    # Feature toggling & resource management
    "enable_", "disable_", "delete_", "remove_", "rename_",

    # Collaboration
    "share_",

    # Discovery & configuration
    "add_", "find_",
)

# Methods that fetch science products (files) rather than metadata. Their results are stored as
# artifacts and returned as descriptors; see executor.py and artifacts.py.
RETRIEVAL_METHOD_RE = re.compile(
    r"^(download_|get_images|get_spectra|get_spectral_template|get_product$|"
    r"get_files_from_tarballs$|load_data$|save_results$)"
)


def function_kind(method_name: str) -> str:
    """'retrieval' for methods that fetch science products, else 'metadata'."""
    return "retrieval" if RETRIEVAL_METHOD_RE.match(method_name) else "metadata"


@dataclass
class ParameterInfo:
    """Information about a function parameter."""
    name: str
    type_hint: str
    default: Any = None
    has_default: bool = False
    description: str = ""


@dataclass
class FunctionInfo:
    """Information about an astroquery function."""
    module_name: str
    class_name: str
    method_name: str
    full_name: str
    description: str
    parameters: list[ParameterInfo] = field(default_factory=list)
    callable: Callable | None = None
    kind: str = "metadata"


def get_type_hint_str(hint: Any) -> str:
    """Convert a type hint to a string representation."""
    if hint is inspect.Parameter.empty:
        return "Any"
    if hasattr(hint, "__name__"):
        return hint.__name__
    return str(hint).replace("typing.", "")


def extract_param_description(docstring: str, param_name: str) -> str:
    """Extract parameter description from docstring."""
    if not docstring:
        return ""

    # Look for numpy-style or Google-style param docs
    lines = docstring.split("\n")
    in_params = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.lower() in ("parameters", "parameters:", "args:", "arguments:"):
            in_params = True
            continue
        if in_params:
            if stripped.startswith(param_name):
                # Found the parameter
                desc_parts = []
                # Get rest of line after param name
                rest = stripped[len(param_name):].lstrip(": ")
                if rest:
                    desc_parts.append(rest)
                # Check following lines for continuation
                for j in range(i + 1, min(i + 5, len(lines))):
                    next_line = lines[j].strip()
                    if not next_line or next_line[0].isalpha() and ":" in next_line[:30]:
                        break
                    desc_parts.append(next_line)
                return " ".join(desc_parts)[:200]
            elif stripped and not stripped[0].isspace() and ":" in stripped[:30]:
                # Another parameter, stop looking
                continue
            elif stripped.lower() in ("returns", "returns:", "raises", "raises:", "examples", "examples:"):
                break
    return ""


def load_class(class_path: str) -> Any:
    """Import the class or instance a registry path points at (e.g. 'astroquery.simbad.Simbad')."""
    parts = class_path.rsplit(".", 1)
    if len(parts) == 2:
        return getattr(importlib.import_module(parts[0]), parts[1])
    return importlib.import_module(class_path)


def _is_exposed(cls: Any, method_name: str) -> bool:
    """Whether a method is offered to clients: public, callable and query-like."""
    if method_name.startswith("_") or method_name in SKIP_METHODS:
        return False

    # Skip properties without evaluating them: some query network services on
    # access (e.g. Simbad.hardlimit fetches TAP capabilities), and one failing
    # would otherwise abort introspection of the whole class
    try:
        static_attr = inspect.getattr_static(cls, method_name)
    except AttributeError:
        return False
    if isinstance(static_attr, property):
        return False

    try:
        method = getattr(cls, method_name, None)
    except Exception as e:
        logger.debug(f"Could not access {method_name}: {e}")
        return False
    if method is None or not callable(method):
        return False

    # Focus on query-like methods and special methods
    matches_prefix = any(method_name.startswith(p) or method_name == p.rstrip("_")
                         for p in QUERY_METHOD_PREFIXES)
    is_special_method = method_name in ALWAYS_INCLUDE_METHODS
    is_useful_classmethod = isinstance(static_attr, (classmethod, staticmethod))
    return matches_prefix or is_special_method or is_useful_classmethod


def _describe_method(module_name: str, class_name: str, method_name: str, method: Callable) -> FunctionInfo:
    sig = inspect.signature(method)
    docstring = inspect.getdoc(method) or ""

    # Get type hints if available
    try:
        hints = get_type_hints(method)
    except Exception:
        hints = {}

    params = []
    for param_name, param in sig.parameters.items():
        if param_name in ("self", "cls"):
            continue
        params.append(ParameterInfo(
            name=param_name,
            type_hint=get_type_hint_str(hints.get(param_name, param.annotation)),
            default=param.default if param.default is not inspect.Parameter.empty else None,
            has_default=param.default is not inspect.Parameter.empty,
            description=extract_param_description(docstring, param_name),
        ))

    return FunctionInfo(
        module_name=module_name,
        class_name=class_name,
        method_name=method_name,
        full_name=f"{module_name}_{method_name}",
        description=docstring.split("\n")[0] if docstring else f"{class_name}.{method_name}",
        parameters=params,
        callable=method,
        kind=function_kind(method_name),
    )


def introspect_object(module_name: str, cls: Any, class_name: str) -> list[FunctionInfo]:
    """List the methods of an already-loaded class or instance that are offered to clients.

    This list is the allowlist: the executor only runs functions that appear in it.
    """
    functions = []
    for method_name in dir(cls):
        if not _is_exposed(cls, method_name):
            continue
        try:
            functions.append(_describe_method(module_name, class_name, method_name, getattr(cls, method_name)))
        except Exception as e:
            logger.debug(f"Could not introspect {class_name}.{method_name}: {e}")
    return functions


def introspect_class(module_name: str, class_path: str) -> list[FunctionInfo]:
    """Introspect a class and extract callable methods.

    Args:
        module_name: Short name for the module (e.g., 'simbad')
        class_path: Full import path (e.g., 'astroquery.simbad.Simbad')

    Returns:
        List of FunctionInfo for exposed methods; empty if the class cannot be imported.
    """
    try:
        return introspect_object(module_name, load_class(class_path), class_path.rsplit(".", 1)[-1])
    except ImportError as e:
        logger.warning(f"Could not import {class_path}: {e}")
    except Exception as e:
        logger.warning(f"Error introspecting {class_path}: {e}")
    return []


def discover_all_functions() -> dict[str, list[FunctionInfo]]:
    """Discover all available functions from configured modules.

    Returns:
        Dict mapping module names to lists of FunctionInfo.
    """
    all_functions = {}

    for module_name, class_path in ASTROQUERY_MODULES.items():
        functions = introspect_class(module_name, class_path)
        if functions:
            all_functions[module_name] = functions
            logger.info(f"Discovered {len(functions)} functions from {module_name}")

    return all_functions


def get_function_by_name(full_name: str) -> FunctionInfo | None:
    """Get a function by its full name (e.g., 'simbad_query_object')."""
    all_funcs = discover_all_functions()
    for module_funcs in all_funcs.values():
        for func in module_funcs:
            if func.full_name == full_name:
                return func
    return None
