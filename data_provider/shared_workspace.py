"""Opt-in bridge. A standalone DSA installation keeps its existing code path."""

import os
import sys
from importlib import import_module
from pathlib import Path


def shared_enabled(capability):
    enabled = os.getenv("STOCK_DATA_SHARED_CAPABILITIES", "").split(",")
    return capability in {item.strip() for item in enabled}


def shared_cache_for(capability):
    if not shared_enabled(capability):
        return None
    return workspace_module("stock_data_shared.config").configured_cache(capability)


def workspace_root():
    """Locate the stock workspace for the nested checkout or its task worktree."""
    checkout_parent = Path(__file__).resolve().parents[2]
    if checkout_parent.parent.name == "tmp":
        stock_root = checkout_parent.parent.parent
        if (stock_root / "stock_data_shared" / "__init__.py").is_file():
            return stock_root
    return checkout_parent


def workspace_module(name):
    workspace = str(workspace_root())
    add_workspace = workspace not in sys.path
    if add_workspace:
        sys.path.insert(0, workspace)
    try:
        return import_module(name)
    except ImportError as exc:
        from .base import DataFetchError

        raise DataFetchError("本地工作区的 stock_data_shared 所需模块不可用") from exc
    finally:
        if add_workspace:
            sys.path.remove(workspace)
