"""Shared file and display utilities inherited from PlexCache-D."""

import logging
import os


def format_bytes(bytes_value: int) -> str:
    """Format bytes into human-readable string (e.g., '1.5 GB').

    This is the canonical implementation — use this everywhere instead of
    creating local _format_size / _format_bytes methods.

    Args:
        bytes_value: Size in bytes to format.

    Returns:
        Human-readable string with appropriate unit.
    """
    size = float(bytes_value)
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if size < 1024 or unit == 'TB':
            return f"{size:.2f} {unit}" if unit != 'B' else f"{int(size)} B"
        size /= 1024
    return f"{size:.2f} TB"


def cleanup_empty_parent_folders(file_path: str, boundary_dir: str) -> int:
    """Remove folders left empty after a file was moved or deleted.

    This is the canonical implementation — use it everywhere instead of writing
    another rmdir walk. Implements the File and Folder Management Policy:
    JellyCache only removes folders it emptied itself, walking up from the
    removed file's parent and stopping at the first non-empty folder or at
    `boundary_dir`.

    Args:
        file_path: Path to the file that was just removed. It does not need to
            still exist — only its parent chain is inspected.
        boundary_dir: Directory to stop at (typically the cache root or the
            mapping's cache_path). Never removed, and nothing above it is
            touched. A `file_path` outside this boundary is a no-op.

    Returns:
        Number of folders removed.
    """
    if not file_path or not boundary_dir:
        return 0

    folders_removed = 0
    current_dir = os.path.dirname(file_path)
    boundary = os.path.normpath(boundary_dir)

    while current_dir:
        normalized_current = os.path.normpath(current_dir)

        # Never remove the boundary itself, and never climb above it. The
        # separator guard stops "/mnt/cache_downloads" from being treated as
        # living inside "/mnt/cache".
        if normalized_current == boundary:
            break
        if not normalized_current.startswith(boundary.rstrip(os.sep) + os.sep):
            break

        try:
            if not os.path.exists(current_dir):
                break

            if os.listdir(current_dir):
                logging.debug(f"Folder not empty, stopping cleanup: {current_dir}")
                break

            os.rmdir(current_dir)
            logging.debug(f"Removed empty folder (JellyCache cleanup): {current_dir}")
            folders_removed += 1

            current_dir = os.path.dirname(current_dir)

        except OSError as e:
            logging.debug(f"Could not remove folder {current_dir}: {type(e).__name__}: {e}")
            break

    return folders_removed
