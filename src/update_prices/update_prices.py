#!/usr/bin/env python3
"""Update the Price column of the Portfolio block in Apple Numbers files.

The script finds the Portfolio table/block, reads tickers from its Ticker
column, fetches prices from the Moscow Exchange ISS API (TQBR board, LAST with
a MARKETPRICE fallback) and writes the prices back into the Price column of the
same block.

Updates are all-or-nothing: if the config, any file, the API request or the
verification fails, no files are modified. No backup files are created.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .api import fetch_moex_prices
from .cli import choose_files
from .parser import (
    PortfolioBlock,
    _col_letter,
    ensure_file_closed,
    find_portfolio_block,
    load_config,
    open_document,
    open_in_numbers,
    save_to_temp,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "portfolios.json"


@dataclass
class PreparedFile:
    path: Path
    doc: Any
    block: PortfolioBlock
    updates: list[tuple[int, str, float, float | None]]
    expected: list[tuple[int, int, float]]


def main() -> int:
    try:
        files = load_config(DEFAULT_CONFIG)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not files:
        print(f"Error: no files listed in {DEFAULT_CONFIG}", file=sys.stderr)
        return 2

    files = choose_files(files)

    # Phase 1: read and validate every document before fetching or writing.
    plans: list[PreparedFile] = []
    has_errors = False
    for index, path in enumerate(files, start=1):
        print(f"\n=== [{index}/{len(files)}] {path} ===")
        if not path.is_file():
            print(f"Error: file not found: {path}", file=sys.stderr)
            has_errors = True
            continue
        try:
            ensure_file_closed(path)
            doc = open_document(path)
            block = find_portfolio_block(doc)
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            has_errors = True
            continue

        print(
            f"Found Portfolio block: sheet={block.sheet_name!r}, table={block.table_name!r}, "
            f"header row={block.header_row + 1}, "
            f"Ticker={_col_letter(block.ticker_col)}, Price={_col_letter(block.price_col)}"
        )
        plans.append(PreparedFile(path, doc, block, [], []))

    if has_errors or len(plans) != len(files):
        print("\nError: some files could not be read. No files were modified.", file=sys.stderr)
        return 2

    # Phase 2: fetch prices for all tickers; any API failure aborts everything.
    all_tickers = [ticker for plan in plans for _, ticker in plan.block.entries]
    try:
        prices, unresolved = fetch_moex_prices(all_tickers)
    except Exception as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        print("No files were modified.", file=sys.stderr)
        return 2

    if unresolved:
        print(
            "\nError: no price found for: " + ", ".join(unresolved),
            file=sys.stderr,
        )
        print("No files were modified.", file=sys.stderr)
        return 1

    # Build update plans and show the preview before touching any file.
    for plan in plans:
        block = plan.block
        for row, ticker in block.entries:
            old_raw = block.table.cell(row, block.price_col).value
            old = float(old_raw) if isinstance(old_raw, (int, float)) else None
            # Prices are stored with 2 decimal places (kopecks). Keeping the
            # same precision also avoids numbers-parser warnings about floats
            # with more than 15 significant digits.
            new_price = round(prices[ticker], 2)
            plan.updates.append((row, ticker, new_price, old))
            plan.expected.append((row, block.price_col, new_price))

        print(f"\n{plan.path}")
        print(f"{'Ticker':<10} {'Old price':>12} {'New price':>12}")
        for _, ticker, new_price, old in plan.updates:
            old_text = (
                f"{old:.4f}".rstrip("0").rstrip(".") if old is not None else "-"
            )
            print(f"{ticker:<10} {old_text:>12} {new_price:>12}")

    # Phase 3: save every changed document to a verified temporary file first.
    pending_replacements: list[tuple[Path, Path]] = []
    try:
        for plan in plans:
            if not plan.expected:
                continue
            for row, _, new_price, _ in plan.updates:
                plan.block.table.write(row, plan.block.price_col, new_price)
            tmp_path = save_to_temp(
                plan.doc,
                plan.path,
                plan.expected,
                plan.block.sheet_name,
                plan.block.table_name,
            )
            pending_replacements.append((tmp_path, plan.path))
    except Exception as exc:
        for tmp_path, _ in pending_replacements:
            if tmp_path.exists():
                tmp_path.unlink()
        print(f"\nError saving files: {exc}", file=sys.stderr)
        print("No files were modified.", file=sys.stderr)
        return 2

    # Phase 4: only after all files are verified, atomically replace originals.
    try:
        for tmp_path, target_path in pending_replacements:
            os.replace(tmp_path, target_path)
    except Exception as exc:
        for tmp_path, _ in pending_replacements:
            if tmp_path.exists():
                tmp_path.unlink()
        print(f"\nError replacing files: {exc}", file=sys.stderr)
        return 2

    # Phase 5: leave the updated portfolio open in Numbers for review.
    for _, target_path in pending_replacements:
        try:
            open_in_numbers(target_path)
        except Exception as exc:
            print(f"Warning: {exc}", file=sys.stderr)

    print(f"\nUpdated {len(pending_replacements)} file(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
