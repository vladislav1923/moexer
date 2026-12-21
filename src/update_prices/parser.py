#!/usr/bin/env python3
"""Read, modify, and save Apple Numbers portfolio files."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from numbers_parser import Document
from numbers_parser.constants import CellType
from numbers_parser.containers import ObjectStore


@dataclass
class PortfolioBlock:
    table: Any
    sheet_name: str
    table_name: str
    header_row: int
    ticker_col: int
    price_col: int
    entries: list[tuple[int, str]]  # (row index, ticker)


def open_document(path: Path) -> Document:
    """Open a Numbers document without requiring the .numbers extension."""
    if path.suffix == ".numbers":
        return Document(path)

    original_allowed_format = ObjectStore.allowed_format
    ObjectStore.allowed_format = lambda self, extension: True
    try:
        return Document(path)
    finally:
        ObjectStore.allowed_format = original_allowed_format


def _norm(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _find_header(table: Any, start_row: int, min_col: int = 0) -> tuple[int, int, int] | None:
    """Return (header_row, ticker_col, price_col) at/after start_row."""
    for row in range(start_row, table.num_rows):
        ticker_col = None
        price_col = None
        for col in range(min_col, table.num_cols):
            name = _norm(table.cell(row, col).value)
            if name == "ticker":
                ticker_col = col
            elif ticker_col is not None and name and (
                name.startswith("price") or name.startswith("цена")
            ):
                price_col = col
                break
        if ticker_col is not None and price_col is not None:
            return row, ticker_col, price_col
    return None


def _collect_entries(table: Any, header_row: int, ticker_col: int) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
    for row in range(header_row + 1, table.num_rows):
        raw = table.cell(row, ticker_col).value
        ticker = str(raw).strip() if raw is not None else ""
        if not ticker:
            # Section headings (e.g. "Float", "Fixed") have no ticker, but the
            # rows below them are still part of the same Portfolio block.
            row_values = [table.cell(row, col).value for col in range(table.num_cols)]
            if all(
                value is None or (isinstance(value, str) and not value.strip())
                for value in row_values
            ):
                break
            continue
        entries.append((row, ticker.upper()))
    return entries


def find_portfolio_block(doc: Document) -> PortfolioBlock:
    """Locate the Portfolio table or Portfolio section inside a table."""
    blocks: list[PortfolioBlock] = []

    for sheet in doc.sheets:
        for table in sheet.tables:
            table_is_portfolio = _norm(table.name) == "portfolio"
            anchor_cells: list[tuple[int, int]] = []

            if not table_is_portfolio:
                for row in range(table.num_rows):
                    for col in range(table.num_cols):
                        if _norm(table.cell(row, col).value) == "portfolio":
                            anchor_cells.append((row, col))

            if not table_is_portfolio and not anchor_cells:
                continue

            for anchor_row, anchor_col in (anchor_cells or [(0, 0)]):
                header = _find_header(
                    table,
                    start_row=anchor_row + (1 if anchor_cells else 0),
                    min_col=anchor_col if anchor_cells else 0,
                )
                if header is None:
                    continue
                header_row, ticker_col, price_col = header
                entries = _collect_entries(table, header_row, ticker_col)
                if not entries:
                    continue
                blocks.append(
                    PortfolioBlock(
                        table=table,
                        sheet_name=sheet.name,
                        table_name=table.name,
                        header_row=header_row,
                        ticker_col=ticker_col,
                        price_col=price_col,
                        entries=entries,
                    )
                )

    if not blocks:
        raise RuntimeError(
            "Portfolio table/block with Ticker and Price columns was not found in the document"
        )
    return blocks[0]


def get_open_processes(path: Path) -> list[str]:
    """Return names of processes that have the file open (checked with lsof)."""
    try:
        result = subprocess.run(
            ["lsof", "-F", "c", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("lsof is required to check whether files are open") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"lsof timed out while checking {path}") from exc

    if result.returncode == 1:
        return []
    if result.returncode != 0:
        error = result.stderr.strip() or f"lsof exited with code {result.returncode}"
        raise RuntimeError(f"cannot check whether {path} is open: {error}")

    processes: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith("c"):
            name = line[1:].strip()
            if name and name not in processes:
                processes.append(name)
    return processes


def close_in_numbers(path: Path) -> None:
    """Close the matching document in Apple Numbers, saving pending changes."""
    script = """
on run argv
    set targetPath to item 1 of argv
    tell application "Numbers"
        repeat with d in documents
            try
                if (POSIX path of (file of d as alias)) is targetPath then
                    close d saving yes
                    exit repeat
                end if
            end try
        end repeat
    end tell
end run
"""
    try:
        result = subprocess.run(
            ["osascript", "-e", script, str(path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("osascript is required to close files in Numbers") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out closing {path} in Numbers") from exc
    if result.returncode != 0:
        error = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"osascript exited with code {result.returncode}"
        )
        raise RuntimeError(f"failed to close {path} in Numbers: {error}")


def ensure_file_closed(path: Path) -> None:
    """Close the file in Numbers if it is open; error if another app holds it."""
    open_processes = get_open_processes(path)
    if not open_processes:
        return
    if "Numbers" not in open_processes:
        apps = ", ".join(open_processes)
        raise RuntimeError(
            f"file is open in another application ({apps}), close it first: {path}"
        )

    print(f"File is open in Numbers, closing: {path}")
    close_in_numbers(path)
    for _ in range(10):
        remaining = get_open_processes(path)
        if not remaining:
            return
        time.sleep(0.2)

    remaining = get_open_processes(path)
    if remaining:
        raise RuntimeError(
            f"file is still open after closing in Numbers "
            f"({', '.join(remaining)}): {path}"
        )


def copy_extended_attributes(src: Path, dst: Path) -> None:
    """Copy macOS extended attributes (including FinderInfo) from src to dst."""
    if sys.platform != "darwin":
        return
    try:
        listed = subprocess.run(
            ["xattr", str(src)], capture_output=True, text=True, timeout=10
        )
    except FileNotFoundError:
        return
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out reading extended attributes of {src}") from exc

    if listed.returncode != 0:
        error = listed.stderr.strip() or f"xattr exited with code {listed.returncode}"
        raise RuntimeError(f"cannot read extended attributes of {src}: {error}")

    for name in listed.stdout.splitlines():
        name = name.strip()
        if not name:
            continue
        try:
            value_result = subprocess.run(
                ["xattr", "-px", name, str(src)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if value_result.returncode != 0:
                error = (
                    value_result.stderr.strip()
                    or f"xattr exited with code {value_result.returncode}"
                )
                raise RuntimeError(
                    f"cannot read extended attribute {name!r} of {src}: {error}"
                )
            hex_value = "".join(value_result.stdout.split())
            write_result = subprocess.run(
                ["xattr", "-wx", name, hex_value, str(dst)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if write_result.returncode != 0:
                error = (
                    write_result.stderr.strip()
                    or f"xattr exited with code {write_result.returncode}"
                )
                raise RuntimeError(
                    f"cannot copy extended attribute {name!r} to {dst}: {error}"
                )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"timed out copying extended attributes to {dst}") from exc


def open_in_numbers(path: Path) -> None:
    """Open a document in Numbers and leave it open."""
    try:
        result = subprocess.run(
            ["open", "-a", "Numbers", str(path.resolve())],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("open is required to open files in Numbers") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out opening {path} in Numbers") from exc
    if result.returncode != 0:
        error = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"open exited with code {result.returncode}"
        )
        raise RuntimeError(f"failed to open {path} in Numbers: {error}")


def _applescript_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def recalculate_in_numbers(
    path: Path,
    sheet_name: str,
    table_name: str,
    updates: list[tuple[int, int, float]],
) -> None:
    """Open a Numbers file, touch updated cells to force recalculation, and save."""
    if not updates:
        return
    target = str(path.resolve())
    try:
        opened = subprocess.run(
            ["open", "-g", "-a", "Numbers", target],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("open is required to open files in Numbers") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out opening {path} in Numbers") from exc
    if opened.returncode != 0:
        error = (
            opened.stderr.strip()
            or opened.stdout.strip()
            or f"open exited with code {opened.returncode}"
        )
        raise RuntimeError(f"failed to open {path} in Numbers: {error}")

    cell_updates = "\n".join(
        f'            set value of cell "{_col_letter(col)}{row + 1}" to '
        f'{f"{price:.10f}".rstrip("0").rstrip(".")}'
        for row, col, price in updates
    )
    script = f"""
on run argv
    set targetPath to item 1 of argv
    tell application "Numbers"
        set targetDoc to missing value
        repeat 100 times
            repeat with d in documents
                try
                    if (POSIX path of (file of d as alias)) is targetPath then
                        set targetDoc to d
                        exit repeat
                    end if
                end try
            end repeat
            if targetDoc is not missing value then exit repeat
            delay 0.1
        end repeat
        if targetDoc is missing value then error "document did not open in Numbers: " & targetPath
        tell table {_applescript_string(table_name)} of sheet {_applescript_string(sheet_name)} of targetDoc
{cell_updates}
        end tell
        delay 0.2
        close targetDoc saving yes
    end tell
end run
"""
    try:
        result = subprocess.run(
            ["osascript", "-e", script, target],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("osascript is required to recalculate in Numbers") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out recalculating {path} in Numbers") from exc
    if result.returncode != 0:
        error = (
            result.stderr.strip()
            or result.stdout.strip()
            or f"osascript exited with code {result.returncode}"
        )
        raise RuntimeError(f"failed to recalculate {path} in Numbers: {error}")


def drop_inactive_currency_formats(doc: Document) -> None:
    """Drop hidden currency formats from cells actively formatted as numbers.

    Cell storage can retain a currency format id alongside an active number
    format. numbers-parser marks the cell as currency again when saving, and
    Numbers then converts recalculated formulas (e.g. integer "Adjust Amount")
    to rubles. Removing the inactive currency format prevents that.
    """
    for sheet in doc.sheets:
        for table in sheet.tables:
            for row in range(table.num_rows):
                for col in range(table.num_cols):
                    cell = table.cell(row, col)
                    if (
                        getattr(cell, "_type", None) == CellType.NUMBER
                        and getattr(cell, "_num_format_id", None) is not None
                        and getattr(cell, "_currency_format_id", None) is not None
                    ):
                        cell._currency_format_id = None
                        cell._extra_bits = getattr(cell, "_extra_bits", 0) & ~0x2 & ~0x800


def save_to_temp(
    doc: Document,
    path: Path,
    expected: list[tuple[int, int, float]],
    sheet_name: str,
    table_name: str,
) -> Path:
    """Save the document to a verified temporary file next to the target."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{portfolio_name(path)}.", suffix=".numbers", dir=str(path.parent)
    )
    os.close(fd)
    os.unlink(tmp_name)
    tmp_path = Path(tmp_name)

    try:
        drop_inactive_currency_formats(doc)
        doc.save(tmp_path)

        # numbers-parser writes cell values but leaves formula result caches
        # untouched; reopen in Numbers, touch changed cells, and let Numbers
        # recalculate dependent formulas (position value, totals, etc.).
        recalculate_in_numbers(tmp_path, sheet_name, table_name, expected)

        # Verify the rewritten document can be opened and contains new values.
        check_doc = open_document(tmp_path)
        check_block = find_portfolio_block(check_doc)
        for row, price_col, expected_price in expected:
            actual = check_block.table.cell(row, price_col).value
            if actual is None or abs(float(actual) - expected_price) > 1e-6:
                raise RuntimeError(
                    f"Verification failed at row {row + 1}: "
                    f"expected {expected_price}, got {actual!r}"
                )

        # Preserve permissions and extended attributes (FinderInfo stores the
        # "hide extension" flag that makes Finder display "Black Pearl").
        os.chmod(tmp_path, stat.S_IMODE(path.stat().st_mode))
        copy_extended_attributes(path, tmp_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    return tmp_path


def resolve_existing_file(path: Path) -> Path:
    """Resolve a configured path, trying with/without the .numbers suffix."""
    if path.is_file():
        return path
    if path.suffix.lower() != ".numbers":
        with_suffix = path.with_name(path.name + ".numbers")
        if with_suffix.is_file():
            return with_suffix
    else:
        without_suffix = path.with_suffix("")
        if without_suffix.is_file():
            return without_suffix
    return path


def load_config(config_path: Path) -> list[Path]:
    """Read a JSON array of Numbers file paths from the config file."""
    if not config_path.is_file():
        raise FileNotFoundError(f"config file not found: {config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, list) or not all(
        isinstance(item, str) and item.strip() for item in data
    ):
        raise ValueError(
            f"{config_path} must contain a JSON array of non-empty file paths"
        )

    base_dir = config_path.resolve().parent
    files: list[Path] = []
    for item in data:
        candidate = Path(item).expanduser()
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        files.append(resolve_existing_file(candidate.resolve()))
    return files


def portfolio_name(path: Path) -> str:
    if path.name.lower().endswith(".numbers"):
        return path.name[: -len(".numbers")]
    return path.name


def _col_letter(col: int) -> str:
    letters = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return letters
