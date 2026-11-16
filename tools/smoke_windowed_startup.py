"""Verify the launcher can import its UI with PyInstaller windowed streams."""

from __future__ import annotations

import sys
import traceback
from pathlib import Path


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project_root))
    real_stdout = sys.stdout
    real_stderr = sys.stderr
    try:
        sys.__stdout__ = None
        sys.__stderr__ = None
        sys.stdout = None  # type: ignore[assignment]
        sys.stderr = None  # type: ignore[assignment]

        import app  # noqa: F401
        import customtkinter  # noqa: F401

        output_types = (type(sys.stdout).__name__, type(sys.stderr).__name__)
    except BaseException:
        sys.stdout = real_stdout
        sys.stderr = real_stderr
        traceback.print_exc(file=real_stderr)
        return 1
    finally:
        sys.__stdout__ = real_stdout
        sys.__stderr__ = real_stderr
        sys.stdout = real_stdout
        sys.stderr = real_stderr

    real_stdout.write(
        "PASS: windowed stdout/stderr are safe before CustomTkinter import "
        f"({output_types[0]}, {output_types[1]})\n"
    )
    real_stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
