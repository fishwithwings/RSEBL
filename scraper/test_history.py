"""Scraper regression tests. Run: python -m unittest discover -s scraper -p 'test_*.py'."""
import json
import unittest
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

import scrape


def page_for(payload, chunk_size=None):
    size = chunk_size or len(payload) or 1
    return ''.join('<script>self.__next_f.push([1,' + json.dumps(payload[i:i+size]) + '])</script>'
                   for i in range(0, len(payload), size))


def record(data):
    return 'a:' + json.dumps(data, ensure_ascii=False) + '\n'


class HistoryParserTests(unittest.TestCase):
    def test_large_arrays_and_chunk_boundaries_keep_ownership(self):
        entries = [{'date': str(date(2020, 1, 1) + timedelta(days=i)), 'close': '28.00'}
                   for i in range(10000)]
        data = [{'symbol': 'BNBL', 'name': 'Quoted "name" འབྲུག', 'history': entries},
                {'history': [{'close': '70', 'date': '2026-11-04'}], 'symbol': 'RICB'},
                {'symbol': 'DPNB', 'history': [{'date': '2026-11-04', 'close': '25'}]}]
        payload = record({'children': data})
        self.assertGreater(len(payload), 400000)
        parsed = scrape.parse_rsc_history(page_for(payload, 137))
        self.assertEqual(len(parsed['BNBL']), 10000)
        self.assertEqual(parsed['BNBL'][-1]['close'], 28.0)
        self.assertEqual(parsed['RICB'], [{'date': '2026-11-04', 'close': 70.0}])
        self.assertEqual(parsed['DPNB'][0]['close'], 25.0)

    def test_duplicate_days_sorted_last_value_wins(self):
        data = {'ticker': 'BNBL', 'history': [
            {'date': '2026-11-03', 'close': '21'},
            {'date': '2026-11-02T06:00:00Z', 'close': '20'},
            {'date': '2026-11-02T09:00:00Z', 'close': '22'},
            None, 'reference', {}, {'date': '2026-11-04', 'close': 'bad'}]}
        self.assertEqual(scrape.parse_rsc_history(page_for(record(data)))['BNBL'],
                         [{'date': '2026-11-02', 'close': 22.0}, {'date': '2026-11-03', 'close': 21.0}])

    def test_unrelated_arrays_not_assigned_to_symbol(self):
        data = [{'symbol': 'BNBL'}, {'history': [{'date': '2026-11-04', 'close': '70'}]}]
        self.assertEqual(scrape.parse_rsc_history(page_for(record(data))), {})

    def test_bad_or_truncated_records_do_not_hide_valid_records(self):
        payload = '0:I["module"]\n1:{broken\n' + record({'script': 'BNBL', 'history': [
            {'date': '2026-11-04', 'close': '23.9'}]}) + 'b:{"symbol":"RICB","history":['
        self.assertEqual(set(scrape.parse_rsc_history(page_for(payload))), {'BNBL'})
        self.assertEqual(scrape.parse_rsc_history('<html></html>'), {})

    def test_longest_repeated_history_is_retained(self):
        long = {'symbol': 'BNBL', 'history': [{'date': '2026-11-03', 'close': '20'},
                                            {'date': '2026-11-04', 'close': '21'}]}
        short = {'symbol': 'BNBL', 'history': long['history'][-1:]}
        self.assertEqual(len(scrape.parse_rsc_history(page_for(record([long, short])))['BNBL']), 2)

    def test_empty_history_cannot_overwrite_any_output(self):
        with patch.object(scrape, 'sync_playwright', return_value=MagicMock()), \
             patch.object(scrape, 'scrape_bsi', return_value=None), \
             patch.object(scrape, 'scrape_stocks', return_value=[]), \
             patch.object(scrape, 'scrape_news', return_value=[]), \
             patch.object(scrape, 'scrape_history', return_value={}), \
             patch.object(scrape, 'save_json') as save:
            with self.assertRaisesRegex(RuntimeError, 'No stock histories'):
                scrape.main()
            save.assert_not_called()

    def test_empty_share_list_cannot_overwrite_any_output(self):
        with patch.object(scrape, 'sync_playwright', return_value=MagicMock()), \
             patch.object(scrape, 'scrape_bsi', return_value=1257.09), \
             patch.object(scrape, 'scrape_stocks', return_value=[]), \
             patch.object(scrape, 'scrape_news', return_value=[]), \
             patch.object(scrape, 'scrape_history', return_value={'BNBL': []}), \
             patch.object(scrape, 'save_json') as save:
            with self.assertRaisesRegex(RuntimeError, 'No securities'):
                scrape.main()
            save.assert_not_called()


class StockParserTests(unittest.TestCase):
    SHARE = {'symbol': 'BNBL', 'shortName': 'BHUTAN NATIONAL BANK LTD.', 'marketCap': 11936960540.25,
             'regularMarketPrice': 24.45, 'regularMarketVolume': 83, 'regularMarketChange': -0.01,
             'regularMarketChangePercent': -0.0408, 'lastTradedVol': '83,919.00',
             'lastTradedVal': '2,051,819.55', 'trailingEps': 0.81}

    def test_each_share_listed_once_with_numbers(self):
        loss = dict(self.SHARE, symbol='BBPL', trailingEps=0)
        page = page_for(record({'data': [self.SHARE, loss, self.SHARE, {'symbol': 'MENU'}]}), 50)
        parsed = scrape.parse_rsc_stocks(page)
        self.assertEqual([s['symbol'] for s in parsed], ['BBPL', 'BNBL'])
        self.assertIsNone(parsed[0]['pe_ratio'])
        self.assertEqual(parsed[1], {
            'symbol': 'BNBL', 'name': 'BHUTAN NATIONAL BANK LTD.', 'pe_ratio': 30.19, 'price': 24.45,
            'change': -0.01, 'change_pct': -0.04, 'volume': 83919.0, 'value': 2051819.55,
            'market_cap': 11936960540.25})

    def test_placeholders_are_not_numbers(self):
        for value in (None, '', 'N/A', 'nan', '-'):
            self.assertIsNone(scrape.parse_number(value))


class FeedTests(unittest.TestCase):
    def test_index_comes_from_the_exchange_feed(self):
        with patch.object(scrape, 'page_json', return_value=[{'index': 1257.09, 'ptChange': '3.56'}]):
            self.assertEqual(scrape.scrape_bsi(None), 1257.09)
        with patch.object(scrape, 'page_json', return_value=[]):
            self.assertIsNone(scrape.scrape_bsi(None))

    def test_news_is_newest_first_with_attachment_links(self):
        feed = [{'title': 'Old', 'file_path': None, 'created_at': '2026-01-01T00:00:00Z'},
                {'title': ' New ', 'file_path': 'announcements/a.pdf', 'created_at': '2026-12-21T00:00:00Z'},
                {'title': '', 'file_path': None, 'created_at': '2026-12-22T00:00:00Z'}]
        with patch.object(scrape, 'page_json', return_value=feed):
            news = scrape.scrape_news(None)
        self.assertEqual([n['title'] for n in news], ['New', 'Old'])
        self.assertEqual(news[0]['url'], 'https://www.services.rsebl.org.bt/agm/storage/announcements/a.pdf')


if __name__ == '__main__':
    unittest.main()
