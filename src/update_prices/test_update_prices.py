import hashlib
from pathlib import Path
from unittest import mock

import pytest
from numbers_parser import Document

import src.update_prices.update_prices as up
from src.update_prices import api, cli, parser


class FakeCell:
    def __init__(self, value=None):
        self.value = value


class FakeTable:
    def __init__(self, rows, name="Table 1"):
        self.name = name
        self._cells = [[FakeCell(value) for value in row] for row in rows]
        self.num_rows = len(rows)
        self.num_cols = len(rows[0]) if rows else 0

    def cell(self, row, col):
        return self._cells[row][col]

    def write(self, row, col, value):
        self._cells[row][col].value = value


class FakeSheet:
    def __init__(self, name, tables):
        self.name = name
        self.tables = tables


class FakeDocument:
    def __init__(self, sheets):
        self.sheets = sheets


def make_fixture(path: Path) -> None:
    doc = Document()
    table = doc.sheets[0].tables[0]
    table.name = "Portfolio"
    table.write(0, 0, "Ticker")
    table.write(0, 1, "Price")
    table.write(1, 0, "GAZP")
    table.write(1, 1, 0.0)
    doc.save(path)


def test_portfolio_name():
    assert parser.portfolio_name(Path("/x/Black Pearl.numbers")) == "Black Pearl"
    assert parser.portfolio_name(Path("/x/Black Pearl")) == "Black Pearl"


def test_find_portfolio_block_inside_table():
    rows = [
        ["Title", "Portfolio", None, None],
        ["Company", "Ticker", "Price, ₽", "Amount"],
        ["Газпром", "GAZP", 100.0, 10],
        ["Лукойл", "LKOH", 200.0, 20],
        [None, None, None, None],
    ]
    table = FakeTable(rows, name="Main")
    doc = FakeDocument([FakeSheet("Sheet 1", [table])])

    block = parser.find_portfolio_block(doc)

    assert block.table is table
    assert block.sheet_name == "Sheet 1"
    assert block.header_row == 1
    assert block.ticker_col == 1
    assert block.price_col == 2
    assert block.entries == [(2, "GAZP"), (3, "LKOH")]


def test_find_portfolio_block_as_separate_table():
    table = FakeTable(
        [["Ticker", "Price"], ["AFLT", None], ["FLOT", None]], name="Portfolio"
    )
    doc = FakeDocument([FakeSheet("Sheet 1", [table])])

    block = parser.find_portfolio_block(doc)

    assert block.entries == [(1, "AFLT"), (2, "FLOT")]
    assert block.ticker_col == 0
    assert block.price_col == 1


def test_find_portfolio_block_skips_section_headings():
    rows = [
        [None, "Portfolio", None, None],
        [None, "Company", "Ticker", "Price, ₽"],
        [None, "Float", None, None],
        [None, "Bond A", "RU0000000001", 1000.0],
        [None, "Fixed", None, None],
        [None, "Bond B", "RU0000000002", 1001.0],
        [None, None, None, None],
        [None, "Not in portfolio", "GAZP", 100.0],
    ]
    table = FakeTable(rows, name="Float And Fix")
    doc = FakeDocument([FakeSheet("Sheet 1", [table])])

    block = parser.find_portfolio_block(doc)

    assert block.header_row == 1
    assert block.ticker_col == 2
    assert block.price_col == 3
    assert block.entries == [
        (3, "RU0000000001"),
        (5, "RU0000000002"),
    ]


def test_find_portfolio_block_not_found():
    table = FakeTable([["Company", "Ticker"]], name="Other")
    doc = FakeDocument([FakeSheet("Sheet 1", [table])])

    with pytest.raises(RuntimeError):
        parser.find_portfolio_block(doc)


def test_resolve_existing_file(tmp_path):
    with_numbers = tmp_path / "port.numbers"
    with_numbers.write_bytes(b"1")
    assert parser.resolve_existing_file(tmp_path / "port") == with_numbers
    assert parser.resolve_existing_file(with_numbers) == with_numbers

    without_extension = tmp_path / "plain"
    without_extension.write_bytes(b"1")
    assert parser.resolve_existing_file(without_extension) == without_extension
    assert parser.resolve_existing_file(tmp_path / "plain.numbers") == without_extension

    missing = tmp_path / "missing"
    assert parser.resolve_existing_file(missing) == missing


def test_load_config_errors_and_resolution(tmp_path):
    with pytest.raises(FileNotFoundError):
        parser.load_config(tmp_path / "missing.json")

    config = tmp_path / "portfolios.json"
    config.write_text("[]", encoding="utf-8")
    assert parser.load_config(config) == []

    config.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        parser.load_config(config)

    (tmp_path / "port.numbers").write_bytes(b"1")
    config.write_text('["port"]', encoding="utf-8")
    assert parser.load_config(config) == [tmp_path / "port.numbers"]


def test_close_in_numbers_matches_by_full_path():
    path = Path("/Users/example/Docs/Club 100.numbers")

    with mock.patch.object(parser.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
        parser.close_in_numbers(path)

    args = run.call_args[0][0]
    assert args[0] == "osascript"
    assert "POSIX path of (file of d as alias)" in args[2]
    assert args[-1] == str(path)


def test_parse_marketdata_and_preferred_price():
    payload = {
        "marketdata": {
            "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
            "data": [
                ["GAZP", "TQBR", 90.1, 91.0],
                ["NVTK", "TQBR", None, 909.0],
                ["GAZP", "SPEQ", 88.0, 89.0],
                ["BAD", "TQBR", None, 0],
            ],
        }
    }
    parsed = api._parse_marketdata(payload)

    assert api._preferred_price(parsed["GAZP"]) == 90.1
    assert parsed["NVTK"] == [("TQBR", 909.0)]
    assert "BAD" not in parsed


def test_fetch_moex_prices_with_fallback():
    def fake_fetch(url):
        if "boards/TQBR" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "LAST", "MARKETPRICE"],
                    "data": [["GAZP", 90.1, 91.0]],
                }
            }
        if "/securities/MTSS.json" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [["MTSS", "TQBR", 250.5, 251.0]],
                }
            }
        if "spbexchange.ru" in url:
            return {"content": []}
        return {
            "marketdata": {
                "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                "data": [],
            }
        }

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_moex_prices(["GAZP", "MTSS", "NOPE"])

    assert prices == {"GAZP": 90.1, "MTSS": 250.5}
    assert unresolved == ["NOPE"]


def test_fetch_moex_prices_bonds_converted_to_rubles():
    def fake_fetch(url):
        if "boards/TQBR" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [],
                }
            }
        if "boards/TQCB" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [["RU000A107W55", "TQCB", 99.82, 99.87]],
                },
                "securities": {
                    "columns": ["SECID", "FACEVALUE"],
                    "data": [["RU000A107W55", 1000]],
                },
            }
        raise AssertionError(f"unexpected URL: {url}")

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_moex_prices(["RU000A107W55"])

    assert unresolved == []
    assert prices == {"RU000A107W55": pytest.approx(998.2)}


def test_fetch_moex_prices_currency_bond_converted_via_fx():
    def fake_fetch(url):
        if "boards/TQBR" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [],
                }
            }
        if "boards/TQCB" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [["RU000A10B347", "TQCB", 100.0, 99.0]],
                },
                "securities": {
                    "columns": ["SECID", "FACEVALUE", "FACEUNIT"],
                    "data": [["RU000A10B347", 400, "CNY"]],
                },
            }
        if "/currency/markets/selt/boards/CETS/" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "LAST", "MARKETPRICE"],
                    "data": [["CNYRUB_TOM", None, 12.5]],
                }
            }
        raise AssertionError(f"unexpected URL: {url}")

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_moex_prices(["RU000A10B347"])

    assert unresolved == []
    assert prices == {"RU000A10B347": pytest.approx(5000.0)}


def test_fetch_moex_prices_bond_fallback():
    def fake_fetch(url):
        if "boards/TQBR" in url or "/shares/securities/" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [],
                }
            }
        if "boards/TQCB" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [],
                },
                "securities": {"columns": ["SECID", "FACEVALUE"], "data": []},
            }
        if "/bonds/securities/RU000A10FEB7.json" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "BOARDID", "LAST", "MARKETPRICE"],
                    "data": [["RU000A10FEB7", "TQCB", 99.01, 99.36]],
                },
                "securities": {
                    "columns": ["SECID", "FACEVALUE"],
                    "data": [["RU000A10FEB7", 1000]],
                },
            }
        raise AssertionError(f"unexpected URL: {url}")

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_moex_prices(["RU000A10FEB7"])

    assert unresolved == []
    assert prices == {"RU000A10FEB7": pytest.approx(990.1)}


def test_fetch_spb_prices_bonds_converted_to_rubles():
    def fake_fetch(url):
        if "/listing/v1/instruments/ru/list" in url:
            return {
                "content": [
                    {
                        "idSecurities": 10660,
                        "srtsCode": "SIBN6P1",
                        "sisinCode": "RU000A10C1S1",
                        "instrumentCategory": "Облигации биржевые",
                        "instrumentKind": "Облигации",
                    },
                    {
                        "idSecurities": 10689,
                        "srtsCode": "SIBN6P2",
                        "sisinCode": "RU000A10C6G5",
                        "instrumentCategory": "Облигации биржевые",
                        "instrumentKind": "Облигации",
                    },
                ]
            }
        if url.endswith("/reader/marketdata/default/rus"):
            return [
                {
                    "srtsCode": "SIBN6P1",
                    "currentPrice": "98,05",
                    "currPrice": "RUB",
                },
                {
                    "srtsCode": "SIBN6P2",
                    "currentPrice": "99,3",
                    "currPrice": "RUB",
                },
            ]
        if "/listing/v1/security/cardBond/ru/10660" in url:
            return {
                "sfaceValue": "100",
                "sfaceValueCurrency": "EUR",
                "scurrencyKotir": "% от номинальной стоимости",
            }
        if "/listing/v1/security/cardBond/ru/10689" in url:
            return {
                "sfaceValue": "1000",
                "sfaceValueCurrency": "CNY",
                "scurrencyKotir": "% от номинальной стоимости",
            }
        if "/currency/markets/selt/boards/CETS/" in url:
            return {
                "marketdata": {
                    "columns": ["SECID", "LAST", "MARKETPRICE"],
                    "data": [
                        ["EUR_RUB__TOM", 89.38, 89.4],
                        ["CNYRUB_TOM", 12.37, 12.38],
                    ],
                }
            }
        raise AssertionError(f"unexpected URL: {url}")

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_spb_prices(
            ["RU000A10C1S1", "RU000A10C6G5"]
        )

    assert unresolved == []
    assert prices["RU000A10C1S1"] == pytest.approx(98.05 * 100 * 89.38 / 100)
    assert prices["RU000A10C6G5"] == pytest.approx(99.3 * 1000 * 12.37 / 100)


def test_fetch_spb_prices_matches_ticker_code():
    def fake_fetch(url):
        if "/listing/v1/instruments/ru/list" in url:
            return {
                "content": [
                    {
                        "idSecurities": 1,
                        "srtsCode": "SIBN6P1",
                        "sisinCode": "RU000A10C1S1",
                        "instrumentCategory": "Облигации биржевые",
                    }
                ]
            }
        if url.endswith("/reader/marketdata/default/rus"):
            return [
                {"srtsCode": "SIBN6P1", "currentPrice": "98,05", "currPrice": "RUB"}
            ]
        if "/listing/v1/security/cardBond/ru/1" in url:
            return {
                "sfaceValue": "100",
                "sfaceValueCurrency": "RUB",
                "scurrencyKotir": "% от номинальной стоимости",
            }
        raise AssertionError(f"unexpected URL: {url}")

    with mock.patch.object(api, "_fetch_json", side_effect=fake_fetch):
        prices, unresolved = api.fetch_spb_prices(["SIBN6P1"])

    assert unresolved == []
    assert prices == {"SIBN6P1": pytest.approx(98.05)}


def test_fetch_spb_prices_api_error():
    with mock.patch.object(api, "_fetch_json", side_effect=RuntimeError("network")):
        with pytest.raises(api.MoexApiError):
            api.fetch_spb_prices(["SIBN6P1"])


def test_fetch_moex_prices_api_error():
    with mock.patch.object(api, "_fetch_json", side_effect=RuntimeError("network")):
        with pytest.raises(api.MoexApiError):
            api.fetch_moex_prices(["GAZP"])


def test_choose_files_numbered_fallback():
    files = [Path("/x/a.numbers"), Path("/x/b.numbers")]

    with (
        mock.patch.object(cli.sys.stdin, "isatty", return_value=False),
        mock.patch("builtins.input", side_effect=["bad", "2"]),
    ):
        assert cli.choose_files(files) == [files[1]]

    with (
        mock.patch.object(cli.sys.stdin, "isatty", return_value=False),
        mock.patch("builtins.input", return_value="0"),
    ):
        assert cli.choose_files(files) == files


def test_main_updates_file(tmp_path):
    target = tmp_path / "port.numbers"
    make_fixture(target)
    config = tmp_path / "portfolios.json"
    config.write_text('["port.numbers"]', encoding="utf-8")

    def fake_fetch(url):
        return {
            "marketdata": {
                "columns": ["SECID", "LAST", "MARKETPRICE"],
                "data": [["GAZP", 123.45, 120.0]],
            }
        }

    with (
        mock.patch.object(up, "DEFAULT_CONFIG", config),
        mock.patch.object(up, "choose_files", side_effect=lambda files: files),
        mock.patch.object(up, "ensure_file_closed"),
        mock.patch.object(parser, "recalculate_in_numbers") as recalc,
        mock.patch.object(up, "open_in_numbers") as open_in_numbers,
        mock.patch.object(api, "_fetch_json", side_effect=fake_fetch),
    ):
        assert up.main() == 0

    assert recalc.call_count == 1
    args = recalc.call_args[0]
    assert args[1:] == ("Sheet 1", "Portfolio", [(1, 1, 123.45)])
    open_in_numbers.assert_called_once_with(target)
    doc = up.open_document(target)
    block = parser.find_portfolio_block(doc)
    assert block.table.cell(1, 1).value == pytest.approx(123.45)
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "port.numbers",
        "portfolios.json",
    ]


def test_main_rounds_price_to_two_decimals(tmp_path):
    target = tmp_path / "port.numbers"
    make_fixture(target)
    config = tmp_path / "portfolios.json"
    config.write_text('["port.numbers"]', encoding="utf-8")

    def fake_fetch(url):
        return {
            "marketdata": {
                "columns": ["SECID", "LAST", "MARKETPRICE"],
                "data": [["GAZP", 123.456, 120.0]],
            }
        }

    with (
        mock.patch.object(up, "DEFAULT_CONFIG", config),
        mock.patch.object(up, "choose_files", side_effect=lambda files: files),
        mock.patch.object(up, "ensure_file_closed"),
        mock.patch.object(parser, "recalculate_in_numbers"),
        mock.patch.object(up, "open_in_numbers"),
        mock.patch.object(api, "_fetch_json", side_effect=fake_fetch),
    ):
        assert up.main() == 0

    doc = up.open_document(target)
    block = parser.find_portfolio_block(doc)
    assert block.table.cell(1, 1).value == pytest.approx(123.46)


def test_drop_inactive_currency_formats():
    doc = Document()
    table = doc.sheets[0].tables[0]
    table.write(0, 0, 1)
    table.write(0, 1, 2)
    number_cell = table.cell(0, 0)
    number_cell._num_format_id = 10
    number_cell._currency_format_id = 3
    number_cell._extra_bits = 0x3
    currency_cell = table.cell(0, 1)
    currency_cell._type = parser.CellType.CURRENCY
    currency_cell._num_format_id = 10
    currency_cell._currency_format_id = 3
    currency_cell._extra_bits = 0x802

    parser.drop_inactive_currency_formats(doc)

    assert number_cell._currency_format_id is None
    assert number_cell._num_format_id == 10
    assert number_cell._extra_bits == 0x1
    assert currency_cell._currency_format_id == 3
    assert currency_cell._extra_bits == 0x802


def test_open_in_numbers_opens_file_without_closing(tmp_path):
    path = tmp_path / "port.numbers"
    path.write_bytes(b"x")

    with mock.patch.object(parser.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
        parser.open_in_numbers(path)

    args = run.call_args[0][0]
    assert args == ["open", "-a", "Numbers", str(path.resolve())]


def test_recalculate_in_numbers_touches_updated_cells(tmp_path):
    path = tmp_path / "port.numbers"
    path.write_bytes(b"x")

    with mock.patch.object(parser.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
        parser.recalculate_in_numbers(
            path, "Sheet 1", "Club 100", [(8, 3, 12309.23), (11, 3, 8500.0)]
        )

    assert run.call_count == 2
    open_args = run.call_args_list[0][0][0]
    assert open_args[:4] == ["open", "-g", "-a", "Numbers"]
    assert open_args[-1] == str(path.resolve())
    osascript_args = run.call_args_list[1][0][0]
    script = osascript_args[2]
    assert 'tell table "Club 100" of sheet "Sheet 1"' in script
    assert 'set value of cell "D9" to 12309.23' in script
    assert 'set value of cell "D12" to 8500' in script
    assert "close targetDoc saving yes" in script


def test_main_api_error_does_not_modify_file(tmp_path):
    target = tmp_path / "port.numbers"
    make_fixture(target)
    config = tmp_path / "portfolios.json"
    config.write_text('["port.numbers"]', encoding="utf-8")
    before = hashlib.sha256(target.read_bytes()).hexdigest()

    with (
        mock.patch.object(up, "DEFAULT_CONFIG", config),
        mock.patch.object(up, "choose_files", side_effect=lambda files: files),
        mock.patch.object(up, "ensure_file_closed"),
        mock.patch.object(api, "_fetch_json", side_effect=RuntimeError("network")),
    ):
        assert up.main() == 2

    assert hashlib.sha256(target.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "port.numbers",
        "portfolios.json",
    ]
