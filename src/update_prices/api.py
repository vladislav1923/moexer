#!/usr/bin/env python3
"""Fetch prices and bond terms from MOEX ISS and SPB Exchange APIs."""

from __future__ import annotations

import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import truststore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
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
