# -*- coding: utf-8 -*-
"""
Regression tests for provider-side A-share stock code conversion.
"""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd

from data_provider.base import DataFetchError, DataFetcherManager, normalize_stock_code
from data_provider.baostock_fetcher import BaostockFetcher
from data_provider.pytdx_fetcher import PytdxFetcher
from data_provider.tushare_fetcher import TushareFetcher


class _RecordingDailyFetcher:
    name = "RecordingDailyFetcher"
    priority = 1

    def __init__(self) -> None:
        self.calls = []

    def get_daily_data(self, stock_code: str, *args, **kwargs) -> pd.DataFrame:
        self.calls.append(stock_code)
        return pd.DataFrame({"date": ["2026-05-22"], "close": [10.0]})


class TestDataFetcherManagerAShareCodes(unittest.TestCase):
    def test_get_daily_data_keeps_user_contract_as_bare_stock_code(self) -> None:
        fetcher = _RecordingDailyFetcher()
        manager = DataFetcherManager(fetchers=[fetcher])

        cases = [
            ("601888", "601888"),
            ("600519.SH", "600519"),
            ("000001", "000001"),
            ("000001.SZ", "000001"),
            ("sz.000001", "000001"),
            ("510300.SH", "510300"),
        ]
        for requested, _ in cases:
            with self.subTest(requested=requested):
                df, source = manager.get_daily_data(requested, days=1)
                self.assertFalse(df.empty)
                self.assertEqual(source, "RecordingDailyFetcher")
        self.assertEqual(fetcher.calls, [expected for _, expected in cases])

    @patch("data_provider.base.record_provider_run")
    def test_explicit_indices_reach_baostock_with_correct_market(self, _record) -> None:
        stock_fetcher = _RecordingDailyFetcher()
        baostock = BaostockFetcher()
        manager = DataFetcherManager(fetchers=[stock_fetcher, baostock])
        cases = [
            ("000001.SH", "sh.000001", "000001.SH"),
            ("SH000001", "sh.000001", "000001.SH"),
            ("sh.000001", "sh.000001", "000001.SH"),
            ("000001.SS", "sh.000001", "000001.SH"),
            ("000300.SH", "sh.000300", "000300.SH"),
            ("399001.SZ", "sz.399001", "399001.SZ"),
            ("sz399001", "sz.399001", "399001.SZ"),
        ]
        for requested, provider_symbol, canonical in cases:
            with self.subTest(requested=requested):
                result = Mock(
                    error_code="0",
                    fields="date,open,high,low,close,volume,amount,pctChg".split(","),
                )
                result.next.side_effect = [True, False]
                result.get_row_data.return_value = ["2026-05-22", "10", "11", "9", "10", "100", "1000", "0"]
                query = Mock(return_value=result)
                client = SimpleNamespace(query_history_k_data_plus=query)
                with patch.object(baostock, "_baostock_session", return_value=nullcontext(client)):
                    df, source = manager.get_daily_data(requested, days=1, end_date="2026-05-22")
                query.assert_called_once()
                self.assertEqual(query.call_args.kwargs["code"], provider_symbol)
                self.assertEqual(df["code"].tolist(), [canonical])
                self.assertEqual(source, "BaostockFetcher")
        self.assertEqual(stock_fetcher.calls, [])

    def test_explicit_index_with_baostock_missing_never_fetches_stock(self) -> None:
        stock_fetcher = _RecordingDailyFetcher()
        manager = DataFetcherManager(fetchers=[stock_fetcher])

        with self.assertRaisesRegex(DataFetchError, "000001[.]SH.*BaoStock"):
            manager.get_daily_data("000001.SH", days=1)

        self.assertEqual(stock_fetcher.calls, [])

    @patch("data_provider.base.record_provider_run")
    def test_explicit_index_with_baostock_error_never_falls_back_to_stock(self, _record) -> None:
        stock_fetcher = _RecordingDailyFetcher()
        baostock = BaostockFetcher()
        manager = DataFetcherManager(fetchers=[stock_fetcher, baostock])

        with patch.object(baostock, "_baostock_session", side_effect=DataFetchError("test failure")):
            with self.assertRaisesRegex(DataFetchError, "000001[.]SH.*失败"):
                manager.get_daily_data("000001.SH", days=1)

        self.assertEqual(stock_fetcher.calls, [])


class TestBaostockAShareCodeConversion(unittest.TestCase):
    def test_convert_bare_stock_codes_to_baostock_format(self) -> None:
        fetcher = BaostockFetcher()

        self.assertEqual(fetcher._convert_stock_code("601888"), "sh.601888")
        self.assertEqual(fetcher._convert_stock_code("600519"), "sh.600519")
        self.assertEqual(fetcher._convert_stock_code("605499"), "sh.605499")
        self.assertEqual(fetcher._convert_stock_code("688981"), "sh.688981")
        self.assertEqual(fetcher._convert_stock_code("000001"), "sz.000001")
        self.assertEqual(fetcher._convert_stock_code("001979"), "sz.001979")
        self.assertEqual(fetcher._convert_stock_code("003816"), "sz.003816")
        self.assertEqual(fetcher._convert_stock_code("300750"), "sz.300750")
        self.assertEqual(fetcher._convert_stock_code("301012"), "sz.301012")

    def test_convert_bare_etf_codes_to_baostock_format(self) -> None:
        fetcher = BaostockFetcher()

        self.assertEqual(fetcher._convert_stock_code("510050"), "sh.510050")
        self.assertEqual(fetcher._convert_stock_code("159919"), "sz.159919")

    def test_convert_suffix_code_uses_internal_provider_format(self) -> None:
        fetcher = BaostockFetcher()

        self.assertEqual(fetcher._convert_stock_code("600519.SH"), "sh.600519")
        self.assertEqual(fetcher._convert_stock_code("000001.SZ"), "sz.000001")

    def test_convert_prefix_code_preserves_explicit_exchange_hint(self) -> None:
        fetcher = BaostockFetcher()

        self.assertEqual(fetcher._convert_stock_code("SH000001"), "sh.000001")
        self.assertEqual(fetcher._convert_stock_code("SH.000001"), "sh.000001")
        self.assertEqual(fetcher._convert_stock_code("SZ600519"), "sz.600519")
        self.assertEqual(fetcher._convert_stock_code("SZ.600519"), "sz.600519")
        self.assertEqual(fetcher._convert_stock_code("ss.600519"), "sh.600519")


class TestPytdxAShareCodeConversion(unittest.TestCase):
    def test_get_market_code_for_bare_stock_codes(self) -> None:
        fetcher = PytdxFetcher(hosts=[])

        self.assertEqual(fetcher._get_market_code("601888"), (1, "601888"))
        self.assertEqual(fetcher._get_market_code("688981"), (1, "688981"))
        self.assertEqual(fetcher._get_market_code("000001"), (0, "000001"))
        self.assertEqual(fetcher._get_market_code("300750"), (0, "300750"))

    def test_get_market_code_preserves_explicit_exchange_hint(self) -> None:
        fetcher = PytdxFetcher(hosts=[])

        self.assertEqual(fetcher._get_market_code("SH000001"), (1, "000001"))
        self.assertEqual(fetcher._get_market_code("SH.000001"), (1, "000001"))
        self.assertEqual(fetcher._get_market_code("SZ600519"), (0, "600519"))
        self.assertEqual(fetcher._get_market_code("SZ.600519"), (0, "600519"))
        self.assertEqual(fetcher._get_market_code("ss.600519"), (1, "600519"))


class TestTushareAShareCodeConversion(unittest.TestCase):
    def test_convert_bare_stock_codes_to_tushare_format(self) -> None:
        fetcher = TushareFetcher()

        self.assertEqual(fetcher._convert_stock_code("605499"), "605499.SH")
        self.assertEqual(fetcher._convert_stock_code("001979"), "001979.SZ")
        self.assertEqual(fetcher._convert_stock_code("003816"), "003816.SZ")
        self.assertEqual(fetcher._convert_stock_code("301012"), "301012.SZ")

    def test_convert_prefix_code_preserves_explicit_exchange_hint(self) -> None:
        fetcher = TushareFetcher()

        self.assertEqual(fetcher._convert_stock_code("SH000001"), "000001.SH")
        self.assertEqual(fetcher._convert_stock_code("SH.000001"), "000001.SH")
        self.assertEqual(fetcher._convert_stock_code("SZ600519"), "600519.SZ")
        self.assertEqual(fetcher._convert_stock_code("SZ.600519"), "600519.SZ")
        self.assertEqual(fetcher._convert_stock_code("ss.600519"), "600519.SH")


class TestNormalizeStockCode(unittest.TestCase):
    def test_normalize_prefixed_dot_code(self) -> None:
        self.assertEqual(normalize_stock_code("SH.600519"), "600519")
        self.assertEqual(normalize_stock_code("sh.600519"), "600519")
        self.assertEqual(normalize_stock_code("SZ.000001"), "000001")
        self.assertEqual(normalize_stock_code("sz.000001"), "000001")
        self.assertEqual(normalize_stock_code("SS600519"), "600519")
        self.assertEqual(normalize_stock_code("SS.600519"), "600519")
        self.assertEqual(normalize_stock_code("600519.SS"), "600519")
        self.assertEqual(normalize_stock_code("BJ.920748"), "920748")


if __name__ == "__main__":
    unittest.main()
