#!/usr/bin/env python3
"""Interactive command-line selection of portfolios."""

from __future__ import annotations

import sys
from pathlib import Path

import questionary

from .parser import portfolio_name


def choose_files(files: list[Path]) -> list[Path]:
    """Show a list of portfolios and return the selected files."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return _choose_files_numbered(files)

    all_value = object()
    choices = [
        questionary.Choice(title=portfolio_name(path), value=path) for path in files
    ]
    choices.append(questionary.Choice(title="Все портфели", value=all_value))

    try:
        selected = questionary.select(
            "Какой портфель обновить?",
            choices=choices,
            instruction="(↑/↓ — перемещение, Enter — выбор)",
        ).ask()
    except (KeyboardInterrupt, EOFError):
        selected = None

    if selected is None:
        print("\nВыбор отменён.", file=sys.stderr)
        raise SystemExit(1)
    if selected is all_value:
        return files
    return [selected]


def _choose_files_numbered(files: list[Path]) -> list[Path]:
    """Numbered fallback for non-interactive terminals."""
    print("\nДоступные портфели:")
    for index, path in enumerate(files, start=1):
        print(f"  {index}. {portfolio_name(path)}")
    print("  0. Все портфели")

    while True:
        try:
            answer = input("\nКакой портфель обновить? Введите номер (0 — все): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nВыбор отменён.", file=sys.stderr)
            raise SystemExit(1)

        if answer.lower() in {"0", "all", "a", "все", "всё"}:
            return files
        if answer.isdigit():
            index = int(answer)
            if 1 <= index <= len(files):
                return [files[index - 1]]
        print(f"Некорректный выбор: {answer!r}. Введите число от 0 до {len(files)}.")
