"""
outpostx > services > desktop_services.py
Cross-platform helpers for opening files, directories, and URLs
with the operating system's default application.

On Linux, external programs must not inherit PyInstaller's
bundled-library search path.

The final flow is:
Tools → Open Data Folder
        ↓
open_data_folder()
        ↓
open_directory(self.paths.data_dir)
        ↓
Windows: os.startfile()
macOS:   open
Linux:   xdg-open with cleaned LD_LIBRARY_PATH
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


class DesktopOpenError(RuntimeError):
    """Raised when a file, directory, or URL cannot be opened."""


def _system_environment() -> dict[str, str]:
    """
    Return an environment suitable for launching an external system program.

    PyInstaller changes LD_LIBRARY_PATH on Linux so the frozen application
    loads its bundled libraries. External programs such as xdg-open and
    kde-open must instead use the operating system's libraries.
    """
    env = os.environ.copy()

    if sys.platform.startswith("linux"):
        original_path = env.get("LD_LIBRARY_PATH_ORIG")

        if original_path:
            env["LD_LIBRARY_PATH"] = original_path
        else:
            env.pop("LD_LIBRARY_PATH", None)

    # print("DEBUG51>>> LD_LIBRARY_PATH      =", env.get("LD_LIBRARY_PATH"))
    # print("DEBUG52>>> LD_LIBRARY_PATH_ORIG =", env.get("LD_LIBRARY_PATH_ORIG"))

    return env


def open_directory(directory: str | Path) -> None:
    """
    Open a directory in the operating system's default file manager.

    Raises:
        DesktopOpenError: If the directory does not exist or cannot be opened.
    """
    path = Path(directory).expanduser().resolve()

    if not path.exists():
        raise DesktopOpenError(f"Directory does not exist:\n{path}")

    if not path.is_dir():
        raise DesktopOpenError(f"Path is not a directory:\n{path}")

    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]

        elif sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        elif sys.platform.startswith("linux"):
            # subprocess.Popen(..., env=...) lets us give only the child process the corrected environment. 
            # start_new_session=True separates the external file manager from OutpostX’s process session.
            subprocess.Popen(
                ["xdg-open", str(path)],
                env=_system_environment(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        else:
            raise DesktopOpenError(
                f"Opening directories is not supported on platform: "
                f"{sys.platform}"
            )


    except FileNotFoundError as exc:
        raise DesktopOpenError(
            f"The operating-system folder-opening utility was not found.\n\n"
            f"Directory:\n{path}"
        ) from exc

    except OSError as exc:
        raise DesktopOpenError(
            f"Unable to open the directory:\n{path}\n\n"
            f"{exc}"
        ) from exc


def open_file(filename: str | Path) -> None:
    """
    #196, 261123
    Open a file using the operating system's default application.

    On Linux, restore the original library search path so external
    applications do not inherit PyInstaller's bundled libraries.

    Raises:
        DesktopOpenError: If the file does not exist or cannot be opened.
    """
    path = Path(filename).expanduser().resolve()

    if not path.exists():
        raise DesktopOpenError(f"File does not exist:\n{path}")

    if not path.is_file():
        raise DesktopOpenError(f"Path is not a file:\n{path}")

    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]

        elif sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        elif sys.platform.startswith("linux"):
            subprocess.Popen(
                ["xdg-open", str(path)],
                env=_system_environment(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        else:
            raise DesktopOpenError(
                f"Opening files is not supported on platform: "
                f"{sys.platform}"
            )

    except FileNotFoundError as exc:
        raise DesktopOpenError(
            f"The operating-system file-opening utility was not found.\n\n"
            f"File:\n{path}"
        ) from exc

    except OSError as exc:
        raise DesktopOpenError(
            f"Unable to open the file:\n{path}\n\n"
            f"{exc}"
        ) from exc

def open_url(url: str) -> None:
    """
    #160, 261124
    Open an HTTP or HTTPS URL using the operating system's
    default web browser.

    On Linux, restore the original library search path so external
    applications do not inherit PyInstaller's bundled libraries.

    Raises:
        DesktopOpenError: If the URL is invalid, unsupported,
        or the browser-opening utility cannot be launched.
    """
    url = url.strip()

    # Only allow HTTP and HTTPS URLs.
    try:
        parsed = urlsplit(url)

        if (
            parsed.scheme.lower() not in ("http", "https")
            or not parsed.hostname
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127
                   for c in url)
        ):
            raise ValueError("Expected a valid HTTP or HTTPS URL.")

        # Accessing port also checks for invalid port numbers.
        _ = parsed.port

    except ValueError as exc:
        raise DesktopOpenError(
            f"Invalid or unsupported URL:\n{url}\n\n"
            f"{exc}"
        ) from exc

    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]

        elif sys.platform == "darwin":
            subprocess.Popen(
                ["open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        elif sys.platform.startswith("linux"):
            subprocess.Popen(
                ["xdg-open", url],
                env=_system_environment(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

        else:
            raise DesktopOpenError(
                f"Opening URLs is not supported on platform: "
                f"{sys.platform}"
            )

    except FileNotFoundError as exc:
        raise DesktopOpenError(
            f"The operating-system URL-opening utility was not found.\n\n"
            f"URL:\n{url}"
        ) from exc

    except OSError as exc:
        raise DesktopOpenError(
            f"Unable to open the URL:\n{url}\n\n"
            f"{exc}"
        ) from exc    