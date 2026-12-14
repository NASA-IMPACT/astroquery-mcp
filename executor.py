"""Look up and run astroquery functions; only functions the introspection exposes can run."""

import inspect
import logging
from typing import Any

from astropy.coordinates import SkyCoord
from astropy import units as u

from artifacts import ArtifactCall, get_store, working_directory
from introspection import ASTROQUERY_MODULES, FunctionInfo, introspect_object, load_class
from limits import Limits, find_row_limit, row_limit_pushdown
from models.errors import MCPError, ErrorCode
from serialization import note_table_urls, serialize_result

logger = logging.getLogger(__name__)

# Output-folder parameters of retrieval functions; pointed at the per-call artifact directory
DOWNLOAD_DIR_PARAMS = ("download_dir", "savedir", "folder", "location")

# Cache for loaded classes
_class_cache: dict[str, Any] = {}
# Per module: the object that was introspected and the functions it exposes, by method name
_exposed_cache: dict[str, tuple[Any, dict[str, FunctionInfo]]] = {}


def get_class_instance(module_name: str) -> Any:
    """Get or create an instance/class for a module.

    Args:
        module_name: Short module name (e.g., 'simbad')

    Returns:
        The class or instance to call methods on.
    """
    if module_name in _class_cache:
        return _class_cache[module_name]

    if module_name not in ASTROQUERY_MODULES:
        raise MCPError(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"Unknown module: {module_name}",
            service="executor",
            recoverable=False,
            suggestion=f"Available modules: {', '.join(ASTROQUERY_MODULES.keys())}",
        )

    try:
        cls = load_class(ASTROQUERY_MODULES[module_name])
    except Exception as e:
        raise MCPError(
            code=ErrorCode.SERVICE_ERROR,
            message=f"Could not import {module_name}: {e}",
            service="executor",
            recoverable=False,
            suggestion="Check that astroquery is installed with required extras",
        )
    _class_cache[module_name] = cls
    return cls


def exposed_functions(module_name: str) -> dict[str, FunctionInfo]:
    """The functions of a module that clients may see and run, by method name.

    Only this module is imported and introspected, and the answer is cached.
    """
    cls = get_class_instance(module_name)
    cached = _exposed_cache.get(module_name)
    if cached is not None and cached[0] is cls:
        return cached[1]
    class_name = ASTROQUERY_MODULES.get(module_name, module_name).rsplit(".", 1)[-1]
    functions = {f.method_name: f for f in introspect_object(module_name, cls, class_name)}
    _exposed_cache[module_name] = (cls, functions)
    return functions


def prepare_argument(value: Any, param_name: str) -> Any:
    """Convert argument values to appropriate types for astroquery.

    Handles special cases like coordinates, units, etc.
    """
    if value is None:
        return None

    # Handle coordinate-like parameters
    coord_params = {"coordinates", "coord", "coords", "position", "pos", "target"}
    if param_name.lower() in coord_params or "coord" in param_name.lower():
        if isinstance(value, dict):
            # Convert dict with ra/dec to SkyCoord
            if "ra" in value and "dec" in value:
                return SkyCoord(
                    ra=value["ra"] * u.deg,
                    dec=value["dec"] * u.deg,
                    frame=value.get("frame", "icrs"),
                )
        elif isinstance(value, str):
            # Try to parse as object name or coordinate string
            try:
                return SkyCoord.from_name(value)
            except Exception:
                try:
                    return SkyCoord(value)
                except Exception:
                    return value

    # Handle radius parameters
    radius_params = {"radius", "rad", "search_radius", "cone_radius"}
    if param_name.lower() in radius_params or "radius" in param_name.lower():
        if isinstance(value, dict):
            # {"value": 5, "unit": "arcmin"}
            val = value.get("value", value.get("v", 1))
            unit_str = value.get("unit", value.get("u", "arcmin"))
            unit = getattr(u, unit_str, u.arcmin)
            return val * unit
        elif isinstance(value, (int, float)):
            # Assume arcmin by default
            return value * u.arcmin

    # Handle width/height for box searches
    if param_name.lower() in {"width", "height"}:
        if isinstance(value, (int, float)):
            return value * u.arcmin
        elif isinstance(value, dict):
            val = value.get("value", 1)
            unit_str = value.get("unit", "arcmin")
            unit = getattr(u, unit_str, u.arcmin)
            return val * unit

    return value


def _resolve_method(cls: Any, function_name: str, kind: str) -> Any:
    """For retrieval functions with an `_async` twin (NED/SDSS get_images, get_spectra, ...),
    call the twin: it returns lazy FileContainers that keep the source URL, instead of parsed
    HDULists that have lost it."""
    if kind == "retrieval" and not function_name.endswith("_async"):
        twin = getattr(cls, f"{function_name}_async", None)
        if twin is not None:
            return twin
    return getattr(cls, function_name, None)


def _call(method: Any, params: dict[str, Any], kind: str, artifacts: ArtifactCall) -> Any:
    """Run the method; retrieval runs inside the per-call artifact directory."""
    if kind != "retrieval":
        return method(**params)
    try:
        accepted = inspect.signature(method).parameters
    except (TypeError, ValueError):
        accepted = {}
    for name in DOWNLOAD_DIR_PARAMS:
        if name in accepted and params.get(name) is None:
            params[name] = str(artifacts.dir)
    # Functions without an output-folder parameter write to the current directory
    with working_directory(artifacts.dir):
        return method(**params)


def _require_exposed(module_name: str, function_name: str) -> FunctionInfo:
    """Return the function's info, or refuse: only functions that list_functions shows may run."""
    info = exposed_functions(module_name).get(function_name)
    if info is None:
        raise MCPError(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"Function not available: {module_name}.{function_name}",
            service="executor",
            recoverable=False,
            suggestion=f"Use astroquery_list_functions('{module_name}') to see the functions that can be run",
        )
    return info


def execute_function(
    module_name: str,
    function_name: str,
    params: dict[str, Any] | None = None,
    max_rows: int | None = None,
    max_items: int | None = None,
) -> dict[str, Any]:
    """Execute an astroquery function dynamically.

    Args:
        module_name: Short module name (e.g., 'simbad')
        function_name: Method name (e.g., 'query_object'); must be one `list_functions` shows
        params: Parameters to pass to the function
        max_rows: Maximum rows kept per result table (None = server default)
        max_items: Maximum elements kept per list-valued table cell (None = server default)

    Returns:
        Serialized result with metadata.
    """
    params = params or {}
    limits = Limits.resolve(max_rows, max_items)

    try:
        # Configure authentication on-demand for services that need it
        if module_name in ("ads", "mast", "mast_catalogs"):
            import os
            from auth import configure_astroquery_auth

            logger.info(f"=== AUTH DEBUG for {module_name} ===")
            logger.info(f"API_DEV_KEY env var present: {bool(os.environ.get('API_DEV_KEY'))}")
            if os.environ.get('API_DEV_KEY'):
                logger.info(f"API_DEV_KEY length: {len(os.environ.get('API_DEV_KEY'))}")

            auth_status = configure_astroquery_auth()
            logger.info(f"Auth configuration result: {auth_status}")
            logger.info(f"=== END AUTH DEBUG ===")

        # Get the class/instance
        cls = get_class_instance(module_name)

        kind = _require_exposed(module_name, function_name).kind
        method = _resolve_method(cls, function_name, kind)

        # Prepare arguments
        prepared_params = {}
        for key, value in params.items():
            prepared_params[key] = prepare_argument(value, key)

        logger.info(f"Executing {module_name}.{function_name} ({kind}) with {list(prepared_params.keys())}")

        artifacts = ArtifactCall(get_store(), module_name, accept_paths=kind == "retrieval")
        try:
            # Execute the function; metadata queries carry the row limit to the archive
            row_limit = limits.max_rows if kind == "metadata" else None
            with row_limit_pushdown(cls, module_name, function_name, method, prepared_params, row_limit) as pushdown:
                result = _call(method, prepared_params, kind, artifacts)

            # Serialize the result; products become artifacts, files written to the call dir too
            note_table_urls(result, artifacts)
            serialized = serialize_result(result, artifacts, limits, pushdown.fetch_rows)
            artifacts.collect_dir()
        finally:
            artifacts.cleanup_if_empty()

        response = {
            "success": True,
            "module": module_name,
            "function": function_name,
            "kind": kind,
            "params": {k: str(v)[:100] for k, v in params.items()},  # Truncate for logging
            "limits": {**limits.to_dict(), "row_limit_in_query": pushdown.via},
            "result": serialized,
        }
        if artifacts.descriptors:
            response["artifacts"] = artifacts.descriptors
        return response

    except MCPError:
        raise
    except TypeError as e:
        # Usually means wrong parameters
        raise MCPError(
            code=ErrorCode.VALIDATION_ERROR,
            message=f"Invalid parameters for {module_name}.{function_name}: {e}",
            service="executor",
            recoverable=False,
            suggestion="Check parameter names and types using astroquery_get_function_info",
            details={"params": list(params.keys())},
        )
    except Exception as e:
        raise MCPError(
            code=ErrorCode.SERVICE_ERROR,
            message=f"Execution failed: {e}",
            service=module_name,
            recoverable=True,
            suggestion="Check parameters and try again",
            details={"function": function_name, "error": str(e)},
        )


def list_modules() -> dict[str, Any]:
    """List available astroquery modules.

    Availability is checked via `importlib.util.find_spec` on the parent
    module, which is cheap (no heavy import side-effects). Actually loading
    a module happens lazily on first use in `get_class_instance`.

    Returns:
        Dict with module information.
    """
    import importlib.util

    modules = []
    for name, path in ASTROQUERY_MODULES.items():
        # Already cached → definitely available
        if name in _class_cache:
            available = True
        else:
            # Check the parent module can be located without importing it
            parent_path = path.rsplit(".", 1)[0] if "." in path else path
            try:
                available = importlib.util.find_spec(parent_path) is not None
            except (ImportError, ValueError):
                available = False

        modules.append({
            "name": name,
            "class_path": path,
            "available": available,
        })

    return {
        "module_count": len(modules),
        "modules": modules,
    }


def _describe_function(f: FunctionInfo, brief: bool) -> dict[str, Any]:
    """FunctionInfo as a response dict; `brief` shortens text for listings."""
    described = {
        "name": f.full_name,
        "module": f.module_name,
        "method": f.method_name,
        "kind": f.kind,
        "description": (f.description[:200] if f.description else "") if brief else f.description,
        "parameters": [
            {
                "name": p.name,
                "type": p.type_hint,
                "required": not p.has_default,
                "default": (str(p.default)[:50] if brief else str(p.default)) if p.has_default else None,
                "description": p.description,
            }
            for p in f.parameters
        ],
    }
    if not brief:
        described["class"] = f.class_name
    return described


def list_functions(module_name: str | None = None) -> dict[str, Any]:
    """List available functions.

    Args:
        module_name: Optional module to filter by

    Returns:
        Dict with function information.
    """
    if module_name:
        if module_name not in ASTROQUERY_MODULES:
            return {"functions": [], "error": f"Module not found: {module_name}"}
        funcs = list(exposed_functions(module_name).values())
    else:
        funcs = []
        for name in ASTROQUERY_MODULES:
            try:
                funcs.extend(exposed_functions(name).values())
            except MCPError as e:
                # One archive failing to import must not hide the others
                logger.warning(f"Skipping {name}: {e.message}")

    function_list = [_describe_function(f, brief=True) for f in funcs]
    return {
        "function_count": len(function_list),
        "functions": function_list,
    }


def get_function_info(module_name: str, function_name: str) -> dict[str, Any]:
    """Get detailed info about a specific function.

    Args:
        module_name: Module name
        function_name: Function name

    Returns:
        Detailed function information, including how the row limit reaches the archive.
    """
    if module_name not in ASTROQUERY_MODULES:
        return {"error": f"Module not found: {module_name}"}

    f = exposed_functions(module_name).get(function_name)
    if f is None:
        return {"error": f"Function not found: {module_name}.{function_name}"}

    described = _describe_function(f, brief=False)
    # None: the archive sends the full result and max_rows is applied afterwards
    described["row_limit_in_query"] = None
    if f.kind == "metadata":
        mechanism = find_row_limit(get_class_instance(module_name), module_name, function_name, f.callable)
        if mechanism is not None:
            described["row_limit_in_query"] = "TOP" if mechanism[0] == "query_text" else mechanism[1]
    return described
