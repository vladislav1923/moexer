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

import json
import os
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import questionary
import truststore
from numbers_parser import Document
from numbers_parser.constants import CellType
from numbers_parser.containers import ObjectStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "portfolios.json"
MOEX_CA_BUNDLE = PROJECT_ROOT / "certs" / "russian_trusted_root_ca.crt"
MOEX_BASE = "https://iss.moex.com"
SPB_BASE = "https://spbexchange.ru/api"
REQUEST_TIMEOUT = 30
USER_AGENT = "moexer/0.1"


def _make_ssl_context() -> ssl.SSLContext:
    # Use the operating system trust store, so installing the certificate into
    # the system keychain/store is enough. An optional local certificate file
    # (gitignored) can be used instead without touching system settings.
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if MOEX_CA_BUNDLE.is_file():
        context.load_verify_locations(cafile=str(MOEX_CA_BUNDLE))
    return context


MOEX_SSL_CONTEXT = _make_ssl_context()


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


def _fetch_json(url: str) -> Any:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(
            request, timeout=REQUEST_TIMEOUT, context=MOEX_SSL_CONTEXT
        ) as response:
            return json.load(response)
    except urllib.error.URLError as exc:
        if url.startswith("https://") and isinstance(exc.reason, ssl.SSLError):
            http_url = "http://" + url[len("https://") :]
            print(
                "Warning: HTTPS certificate could not be verified; "
                f"falling back to {http_url}",
                file=sys.stderr,
            )
            return _fetch_json(http_url)
        raise


def _pick_price(last: Any, market: Any) -> float | None:
    for value in (last, market):
        if value is None:
            continue
        try:
            price = float(value)
        except (TypeError, ValueError):
            continue
        if price > 0:
            return price
    return None


def _parse_marketdata(payload: Any) -> dict[str, list[tuple[str, float]]]:
    """Map SECID -> list of (BOARDID, price) from an ISS marketdata payload."""
    section = (payload or {}).get("marketdata") or {}
    columns = section.get("columns") or []
    rows = section.get("data") or []
    index = {name: i for i, name in enumerate(columns)}
    if not rows or "SECID" not in index:
        return {}

    result: dict[str, list[tuple[str, float]]] = {}
    for row in rows:
        ticker = str(row[index["SECID"]]).strip().upper()
        price = _pick_price(
            row[index["LAST"]] if "LAST" in index else None,
            row[index["MARKETPRICE"]] if "MARKETPRICE" in index else None,
        )
        if price is None:
            continue
        board = str(row[index["BOARDID"]]) if "BOARDID" in index else "TQBR"
        result.setdefault(ticker, []).append((board, price))
    return result


def _preferred_price(
    candidates: list[tuple[str, float]], preferred_board: str = "TQBR"
) -> float:
    for board, price in candidates:
        if board == preferred_board:
            return price
    return candidates[0][1]


def _parse_bond_terms(payload: Any) -> dict[str, tuple[float, str]]:
    """Map SECID -> (face value, face currency) from an ISS securities payload."""
    section = (payload or {}).get("securities") or {}
    columns = section.get("columns") or []
    rows = section.get("data") or []
    index = {name: i for i, name in enumerate(columns)}
    if not rows or "SECID" not in index or "FACEVALUE" not in index:
        return {}

    result: dict[str, tuple[float, str]] = {}
    for row in rows:
        ticker = str(row[index["SECID"]]).strip().upper()
        try:
            facevalue = float(row[index["FACEVALUE"]])
        except (TypeError, ValueError):
            continue
        if facevalue <= 0:
            continue
        faceunit = (
            str(row[index["FACEUNIT"]]).strip().upper()
            if "FACEUNIT" in index and row[index["FACEUNIT"]] is not None
            else "SUR"
        )
        result[ticker] = (facevalue, faceunit or "SUR")
    return result


RUB_FACEUNITS = {"SUR", "RUB"}
FX_SECIDS = {
    "USD": "USD000UTSTOM",
    "EUR": "EUR_RUB__TOM",
    "CNY": "CNYRUB_TOM",
}


def _fetch_fx_rates(currencies: set[str]) -> dict[str, float]:
    """Fetch RUB exchange rates from the MOEX currency market."""
    wanted = {
        currency: FX_SECIDS[currency]
        for currency in currencies
        if currency not in RUB_FACEUNITS and currency in FX_SECIDS
    }
    if not wanted:
        return {}

    url = (
        f"{MOEX_BASE}/iss/engines/currency/markets/selt/boards/CETS/securities.json"
        f"?iss.meta=off&iss.only=marketdata"
        f"&marketdata.columns=SECID,LAST,MARKETPRICE"
    )
    marketdata = _request_marketdata(url)
    rates: dict[str, float] = {}
    for currency, secid in wanted.items():
        candidates = marketdata.get(secid)
        if candidates:
            rates[currency] = _preferred_price(candidates)
    return rates


def _bond_price_rub(
    percent_price: float,
    facevalue: float,
    faceunit: str,
    fx_rates: dict[str, float],
) -> float | None:
    """Convert a bond price quoted as % of face value into rubles."""
    if faceunit in RUB_FACEUNITS:
        rate = 1.0
    else:
        rate = fx_rates.get(faceunit)
        if rate is None:
            return None
    return percent_price * facevalue * rate / 100.0


class MoexApiError(RuntimeError):
    """Raised when the MOEX ISS API cannot provide market data."""


def _request_marketdata(url: str) -> dict[str, list[tuple[str, float]]]:
    try:
        payload = _fetch_json(url)
    except Exception as exc:
        raise MoexApiError(f"MOEX API request failed: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("marketdata"), dict):
        raise MoexApiError("MOEX API returned an unexpected response")
    section = payload["marketdata"]
    if not isinstance(section.get("columns"), list) or not isinstance(
        section.get("data"), list
    ):
        raise MoexApiError("MOEX API returned malformed marketdata")
    return _parse_marketdata(payload)


def _request_bond_marketdata(
    url: str,
) -> tuple[dict[str, list[tuple[str, float]]], dict[str, tuple[float, str]]]:
    """Fetch bond market data together with face values and currencies."""
    try:
        payload = _fetch_json(url)
    except Exception as exc:
        raise MoexApiError(f"MOEX API request failed: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("marketdata"), dict):
        raise MoexApiError("MOEX API returned an unexpected response")
    section = payload["marketdata"]
    if not isinstance(section.get("columns"), list) or not isinstance(
        section.get("data"), list
    ):
        raise MoexApiError("MOEX API returned malformed marketdata")
    return _parse_marketdata(payload), _parse_bond_terms(payload)


def _bond_url(path: str, columns: str) -> str:
    return (
        f"{MOEX_BASE}/iss/engines/stock/markets/bonds/{path}"
        f"?iss.meta=off&iss.only=marketdata,securities"
        f"&marketdata.columns={columns}"
        f"&securities.columns=SECID,FACEVALUE,FACEUNIT"
    )


def _parse_spb_number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    text = str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not text or text in {"-", "—"}:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return number if number > 0 else None


def _request_spb_json(path: str) -> Any:
    url = f"{SPB_BASE}{path}"
    try:
        return _fetch_json(url)
    except Exception as exc:
        raise MoexApiError(f"SPB Exchange API request failed: {exc}") from exc


def _parse_spb_instruments(payload: Any) -> dict[str, dict[str, Any]]:
    """Map SRTS code and ISIN to SPB instrument metadata."""
    rows = payload.get("content") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise MoexApiError("SPB Exchange API returned malformed instruments")

    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("srtsCode") or "").strip().upper()
        isin = str(row.get("sisinCode") or "").strip().upper()
        if not code and not isin:
            continue
        info = {
            "id": row.get("idSecurities"),
            "code": code,
            "category": str(
                row.get("instrumentCategory") or row.get("securityKind") or ""
            ).lower(),
            "kind": str(row.get("instrumentKind") or "").lower(),
            "quote_currency": str(
                row.get("classCurrency") or row.get("currPrice") or ""
            ).lower(),
        }
        if code:
            result[code] = info
        if isin:
            result[isin] = info
    return result


def _parse_spb_prices(payload: Any) -> dict[str, tuple[float, str]]:
    """Map SRTS code -> (current price, price currency) from SPB market data."""
    if not isinstance(payload, list):
        raise MoexApiError("SPB Exchange API returned malformed marketdata")

    result: dict[str, tuple[float, str]] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        code = str(row.get("srtsCode") or "").strip().upper()
        price = _parse_spb_number(row.get("currentPrice"))
        if not code or price is None:
            continue
        currency = str(row.get("currPrice") or "RUB").strip().upper()
        result[code] = (price, currency)
    return result


def _parse_spb_bond_terms(card: Any) -> tuple[float | None, str, bool]:
    """Return (face value, face currency, quoted as % of face) from an SPB card."""
    if not isinstance(card, dict):
        raise MoexApiError("SPB Exchange API returned malformed bond card")

    facevalue = _parse_spb_number(card.get("sfaceValue"))
    faceunit = str(card.get("sfaceValueCurrency") or "RUB").strip().upper()
    if faceunit in {"RUR", "SUR"}:
        faceunit = "RUB"
    kotirovka = str(card.get("scurrencyKotir") or "").lower()
    is_percent = "%" in kotirovka or "процент" in kotirovka
    return facevalue, faceunit, is_percent


def fetch_spb_prices(tickers: list[str]) -> tuple[dict[str, float], list[str]]:
    """Fetch prices from the public SPB Exchange web API.

    SPB is used as a fallback for instruments missing from MOEX ISS. Bond
    prices are quoted as a percentage of face value and converted to rubles
    using MOEX currency-market FX rates.
    """
    unique = list(dict.fromkeys(tickers))
    prices: dict[str, float] = {}
    if not unique:
        return prices, []

    instruments = _parse_spb_instruments(
        _request_spb_json("/listing/v1/instruments/ru/list?size=1000")
    )
    matched = {
        ticker: instruments[ticker.upper()]
        for ticker in unique
        if ticker.upper() in instruments and instruments[ticker.upper()].get("code")
    }
    if not matched:
        return prices, unique

    spb_prices = _parse_spb_prices(
        _request_spb_json("/reader/marketdata/default/rus")
    )

    bond_cards: dict[Any, tuple[float | None, str, bool]] = {}
    needed_currencies: set[str] = set()
    for ticker, info in matched.items():
        code = info["code"]
        is_bond = "облигац" in info["category"] or "bond" in info["kind"]
        if not is_bond or code not in spb_prices:
            continue
        instrument_id = info.get("id")
        if instrument_id is None:
            continue
        if instrument_id not in bond_cards:
            bond_cards[instrument_id] = _parse_spb_bond_terms(
                _request_spb_json(
                    f"/listing/v1/security/cardBond/ru/{instrument_id}"
                )
            )
        facevalue, faceunit, is_percent = bond_cards[instrument_id]
        if facevalue is not None and is_percent:
            needed_currencies.add(faceunit)

    fx_rates = _fetch_fx_rates(needed_currencies)

    unresolved: list[str] = []
    for ticker in unique:
        info = matched.get(ticker)
        if info is None:
            unresolved.append(ticker)
            continue
        code = info["code"]
        price_row = spb_prices.get(code)
        if price_row is None:
            unresolved.append(ticker)
            continue
        price, price_currency = price_row

        is_bond = "облигац" in info["category"] or "bond" in info["kind"]
        if is_bond:
            instrument_id = info.get("id")
            terms = bond_cards.get(instrument_id)
            if terms is None:
                unresolved.append(ticker)
                continue
            facevalue, faceunit, is_percent = terms
            if facevalue is None:
                unresolved.append(ticker)
                continue
            if is_percent:
                converted = _bond_price_rub(price, facevalue, faceunit, fx_rates)
            else:
                converted = _convert_currency(price, faceunit, fx_rates)
        else:
            converted = _convert_currency(price, price_currency, fx_rates)

        if converted is None:
            unresolved.append(ticker)
        else:
            prices[ticker] = converted

    return prices, unresolved


def _convert_currency(
    value: float, currency: str, fx_rates: dict[str, float]
) -> float | None:
    currency = currency.strip().upper()
    if currency in RUB_FACEUNITS:
        return value
    rate = fx_rates.get(currency)
    if rate is None:
        return None
    return value * rate


def fetch_moex_prices(tickers: list[str]) -> tuple[dict[str, float], list[str]]:
    """Fetch prices for tickers from MOEX ISS, with an SPB fallback."""
    unique = list(dict.fromkeys(tickers))
    prices: dict[str, float] = {}
    if not unique:
        return prices, []

    columns = "SECID,BOARDID,LAST,MARKETPRICE"
    shares_url = (
        f"{MOEX_BASE}/iss/engines/stock/markets/shares/boards/TQBR/securities.json"
        f"?iss.meta=off&iss.only=marketdata&marketdata.columns={columns}"
    )
    bulk = _request_marketdata(shares_url)

    missing: list[str] = []
    for ticker in unique:
        if ticker in bulk and bulk[ticker]:
            prices[ticker] = _preferred_price(bulk[ticker], "TQBR")
        else:
            missing.append(ticker)

    # Bonds are quoted in percent of their face value and may be denominated in
    # RUB, USD, EUR or CNY. Fetch them in one bulk request and convert to rubles,
    # which is what the Numbers table stores.
    if missing:
        bonds_bulk, bond_terms = _request_bond_marketdata(
            _bond_url("boards/TQCB/securities.json", columns)
        )
        needed_currencies = {
            bond_terms[ticker][1]
            for ticker in missing
            if ticker in bonds_bulk
            and bonds_bulk[ticker]
            and ticker in bond_terms
        }
        fx_rates = _fetch_fx_rates(needed_currencies)
        still_missing: list[str] = []
        for ticker in missing:
            if ticker in bonds_bulk and bonds_bulk[ticker] and ticker in bond_terms:
                facevalue, faceunit = bond_terms[ticker]
                converted = _bond_price_rub(
                    _preferred_price(bonds_bulk[ticker], "TQCB"),
                    facevalue,
                    faceunit,
                    fx_rates,
                )
                if converted is not None:
                    prices[ticker] = converted
                    continue
            still_missing.append(ticker)
        missing = still_missing

    unresolved: list[str] = []
    for ticker in missing:
        shares_fallback_url = (
            f"{MOEX_BASE}/iss/engines/stock/markets/shares/securities/{ticker}.json"
            f"?iss.meta=off&iss.only=marketdata"
            f"&marketdata.columns={columns}"
        )
        found = _request_marketdata(shares_fallback_url)
        if ticker in found and found[ticker]:
            prices[ticker] = _preferred_price(found[ticker], "TQBR")
            continue

        bonds_fallback_url = _bond_url(f"securities/{ticker}.json", columns)
        found_bonds, bond_terms = _request_bond_marketdata(bonds_fallback_url)
        if ticker in found_bonds and found_bonds[ticker] and ticker in bond_terms:
            facevalue, faceunit = bond_terms[ticker]
            fx_rates = _fetch_fx_rates({faceunit})
            converted = _bond_price_rub(
                _preferred_price(found_bonds[ticker], "TQCB"),
                facevalue,
                faceunit,
                fx_rates,
            )
            if converted is not None:
                prices[ticker] = converted
                continue
        unresolved.append(ticker)

    if unresolved:
        spb_prices, still_unresolved = fetch_spb_prices(unresolved)
        prices.update(spb_prices)
        unresolved = still_unresolved

    return prices, unresolved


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


@dataclass
class PreparedFile:
    path: Path
    doc: Any
    block: PortfolioBlock
    updates: list[tuple[int, str, float, float | None]]
    expected: list[tuple[int, int, float]]


def portfolio_name(path: Path) -> str:
    if path.name.lower().endswith(".numbers"):
        return path.name[: -len(".numbers")]
    return path.name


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


def _col_letter(col: int) -> str:
    letters = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


if __name__ == "__main__":
    raise SystemExit(main())
