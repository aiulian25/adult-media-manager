"""The one rule for which paths the API may touch (F05).

Routes must enforce this themselves. A check that only exists in the UI's helper
calls does nothing for a direct request. Pure logic, no platform code: the caller
passes in whether the allowlist applies.
"""

from pathlib import Path

FORBIDDEN_MESSAGE = "Path not in an allowed media directory"


def is_path_allowed(path: Path, *, roots, unrestricted: bool, state_dir: Path,
                    protected_trees=()) -> bool:
    """Whether ``path``, after following every symlink, may be used.

    Relative paths are refused because they would depend on the server's working
    directory. AMM's own state (files directly in ``state_dir``, plus
    ``protected_trees``) is refused in every mode, since it holds API keys and
    history. A media folder under the data directory stays usable.
    """
    if not path.is_absolute():
        return False
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if _is_application_state(resolved, state_dir, protected_trees):
        return False
    if unrestricted:
        return True
    return any(resolved.is_relative_to(root) for root in roots)


def _is_application_state(resolved: Path, state_dir: Path, protected_trees) -> bool:
    if resolved == state_dir:
        return True
    if resolved.parent == state_dir and not resolved.is_dir():
        return True
    return any(resolved.is_relative_to(tree) for tree in protected_trees)
