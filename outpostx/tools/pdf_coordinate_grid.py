"""
Build: 
cd outpostpmx/outpostx
pyinstaller --onefile --clean --name pdf_coordinate_grid tools\pdf_coordinate_grid.py

Test Cases when running the executable:
1. pdf_coordinate_grid
2. pdf_coordinate_grid --help
3. pdf_coordinate_grid --version
4. pdf_coordinate_grid SCCO.ICS213.pdf
5. pdf_coordinate_grid bogus.pdf
6. pdf_coordinate_grid something.txt
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# #191 - Allow direct execution of the standalone utility.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.pdf_grid_service import create_coordinate_grid

VERSION = "1.0"

def main() -> int:
    """
    This program gives us four useful behaviors

        pdf_coordinate_grid
    pdf_coordinate_grid --help
    pdf_coordinate_grid --version
    pdf_coordinate_grid SCCO.ICS213.pdf
    """
    parser = argparse.ArgumentParser(
        prog="pdf_coordinate_grid",
        description=(
            "Create a PDF coordinate grid for developing "
            "OutpostX .opxform form definitions."
        ),
    )

    parser.add_argument(
        "input_pdf",
        nargs="?",
        help="PDF file on which to overlay the coordinate grid.",
    )

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {VERSION}",
    )

    args = parser.parse_args()

    # With no arguments, display help rather than silently exiting.
    if not args.input_pdf:
        parser.print_help()
        return 0

    input_path = Path(args.input_pdf).expanduser().resolve()

    if not input_path.exists():
        print(f"PDF not found: {input_path}")
        return 1

    if input_path.suffix.lower() != ".pdf":
        print(f"Input file is not a PDF: {input_path}")
        return 1

    output_path = input_path.with_name(
        f"{input_path.stem}-grid.pdf"
    )

    try:
        create_coordinate_grid(input_path, output_path)
    except Exception as exc:
        print(f"Unable to create coordinate grid: {exc}")
        return 1

    print(f"Coordinate grid created: {output_path}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())