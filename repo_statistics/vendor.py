#!/usr/bin/env python

from pathlib import PurePath

from .ai_detection import VENDOR_DIR_NAMES

###############################################################################


def in_vendor_dir(rel_path: str | PurePath) -> bool:
    """Check whether any parent directory of the repo-relative path is a vendor dir."""
    parts = PurePath(rel_path).parts[:-1]
    return any(part.lower() in VENDOR_DIR_NAMES for part in parts)


__all__ = ["VENDOR_DIR_NAMES", "in_vendor_dir"]
