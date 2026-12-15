# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

from openpyxl import Workbook

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from ship_tracking.payment_calc import calculate_payment_ratios
from ship_tracking.payment_service import PAYMENT_CONFIG


def _save_workbook(path, sheets):
    workbook = Workbook()
    default_sheet = workbook.active
    first = True
    for name, rows in sheets.items():
        sheet = default_sheet if first else workbook.create_sheet()
        sheet.title = str(name)
        first = False
        for row in rows:
            sheet.append(row)
    workbook.save(path)


def _write_table_b(path, rows_2026):
    header_2024 = ['金额（小）', '手续费', '合同号', '币种', '梯号', '备注']
    header_other = ['收款金额', '实收手续费', '合同号', '币种', '梯号', '备注']
    _save_workbook(path, {
        '2024': [header_2024],
        '2025': [header_other],
        '2026': [header_other] + rows_2026,
    })


def _write_table_e(path, rows):
    _save_workbook(path, {
        0: [
            ['合同回款明细'],
            ['金额单位：元'],
            ['合同编号', '标的编号', '款项类型', '回款金额(原币)', '币种'],
        ] + rows,
    })


def _write_table_r(path):
    header = ['合同号', '金额', '回款性质']
    _save_workbook(path, {'2025': [header], '2026': [header]})


def _write_exchange_rate(path):
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('项目\t汇率\n')
        handle.write('1美元对人民币\t6.8167\n')


class ContractFullPaymentTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        base = self.temp_dir.name
        self.files = {
            'table_b': os.path.join(base, 'table_b.xlsx'),
            'table_e': os.path.join(base, 'table_e.xlsx'),
            'table_r': os.path.join(base, 'table_r.xlsx'),
            'exchange_rate': os.path.join(base, 'rate.txt'),
        }
        self.ledger_rows = [
            {
                'ladder_no': 'DHT-261733T/1#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 20245,
                'contract_amount_rmb': 135937.08, 'exchange_rate': 6.7146,
                'payment_ratio': 0.7074,
            },
            {
                'ladder_no': 'DHT-261733T/2#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 20245,
                'contract_amount_rmb': 135937.08, 'exchange_rate': 6.7146,
                'payment_ratio': 0.6835,
            },
            {
                'ladder_no': 'DHT-261733T/3#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 18545,
                'contract_amount_rmb': 124522.26, 'exchange_rate': 6.7146,
                'payment_ratio': 0.6835,
            },
        ]
        self.tracking_rows = [
            {
                'ladder_key': row['ladder_no'], 'ladder_no': row['ladder_no'],
                'contract_no': row['contract_no'], 'payment_ratio': row['payment_ratio'],
            }
            for row in self.ledger_rows
        ]
        _write_table_e(self.files['table_e'], [
            ['DHT-261733T', 'DHT-261733T/1#', '抵佣金', 435, '美元'],
        ])
        _write_table_r(self.files['table_r'])
        _write_exchange_rate(self.files['exchange_rate'])

    def tearDown(self):
        self.temp_dir.cleanup()

    def _run(self, b_rows):
        _write_table_b(self.files['table_b'], b_rows)
        return calculate_payment_ratios(
            self.ledger_rows, self.tracking_rows, self.files,
            self.files['exchange_rate'], PAYMENT_CONFIG,
        )

    def test_contract_total_reaching_contract_amount_overrides_all_ladders_to_100(self):
        b_rows = [
            ['9190', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['7990', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['4260', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9820', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9090', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9140', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9040', '10', 'DHT-261733T', '美元', '1#-3#', ''],
        ]
        result = self._run(b_rows)
        by_ladder = {row['ladder_no']: row for row in result['results']}
        for ladder_no in ('DHT-261733T/1#', 'DHT-261733T/2#', 'DHT-261733T/3#'):
            row = by_ladder[ladder_no]
            self.assertEqual(row['write_ratio'], 1.0)
            self.assertEqual(row['display_ratio'], 1.0)
            self.assertEqual(row['pending_rmb'], 0.0)
            self.assertIn('合同整体回款达到合同额', row['message'])
        self.assertAlmostEqual(by_ladder['DHT-261733T/2#']['calculated_ratio'], 0.9926, places=4)
        self.assertTrue(by_ladder['DHT-261733T/2#']['allocations'])
        self.assertEqual(result['stats']['contract_full_count'], 1)
        self.assertEqual(result['stats']['contract_full_ladder_count'], 3)

    def test_contract_total_below_contract_amount_keeps_original_ratios(self):
        _write_table_e(self.files['table_e'], [])
        result = self._run([
            ['9190', '10', 'DHT-261733T', '美元', '1#-3#', ''],
        ])
        for row in result['results']:
            self.assertLess(row['write_ratio'], 1.0)
            self.assertNotIn('合同整体回款达到合同额', row['message'])
        self.assertEqual(result['stats'].get('contract_full_count'), 0)

    def test_tolerance_boundary(self):
        _write_table_e(self.files['table_e'], [])
        self.ledger_rows = [dict(self.ledger_rows[0], payment_ratio=0.5)]
        self.tracking_rows = [dict(self.tracking_rows[0])]
        result = self._run([
            ['20244.99', '0', 'DHT-261733T', '美元', '1#', ''],
        ])
        self.assertEqual(result['results'][0]['write_ratio'], 1.0)
        result = self._run([
            ['20244.98', '0', 'DHT-261733T', '美元', '1#', ''],
        ])
        self.assertLess(result['results'][0]['write_ratio'], 1.0)

    def test_multi_currency_contract_compares_in_rmb(self):
        _write_table_e(self.files['table_e'], [])
        self.ledger_rows = [
            {
                'ladder_no': 'DHT-261733T/1#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 10000,
                'contract_amount_rmb': 70000, 'exchange_rate': 7,
                'payment_ratio': 0.5,
            },
            {
                'ladder_no': 'DHT-261733T/2#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 10000,
                'contract_amount_rmb': 70000, 'exchange_rate': 7,
                'payment_ratio': 0.5,
            },
        ]
        self.tracking_rows = [
            {
                'ladder_key': row['ladder_no'], 'ladder_no': row['ladder_no'],
                'contract_no': row['contract_no'], 'payment_ratio': row['payment_ratio'],
            }
            for row in self.ledger_rows
        ]
        result = self._run([
            ['5000', '0', 'DHT-261733T', '美元', '1#', ''],
            ['105000', '0', 'DHT-261733T', '人民币', '2#', ''],
        ])
        self.assertEqual({row['write_ratio'] for row in result['results']}, {1.0})

    def test_invalid_contract_amount_does_not_override(self):
        _write_table_e(self.files['table_e'], [])
        self.ledger_rows = [
            dict(
                self.ledger_rows[0], contract_amount_orig=0,
                contract_amount_rmb=0, payment_ratio=0,
            )
        ]
        self.tracking_rows = [dict(self.tracking_rows[0])]
        result = self._run([
            ['1000', '0', 'DHT-261733T', '美元', '1#', ''],
        ])
        self.assertEqual(result['results'][0]['write_ratio'], 0.0)

    def test_no_payment_ladder_is_overridden_when_contract_is_full(self):
        _write_table_e(self.files['table_e'], [])
        self.ledger_rows = [
            {
                'ladder_no': 'DHT-261733T/1#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 10000,
                'contract_amount_rmb': 70000, 'exchange_rate': 7,
                'payment_ratio': 0.5,
            },
            {
                'ladder_no': 'DHT-261733T/2#', 'contract_no': 'DHT-261733T',
                'currency': '美元', 'contract_amount_orig': 10000,
                'contract_amount_rmb': 70000, 'exchange_rate': 7,
                'payment_ratio': 0.0,
            },
        ]
        self.tracking_rows = [
            {
                'ladder_key': row['ladder_no'], 'ladder_no': row['ladder_no'],
                'contract_no': row['contract_no'], 'payment_ratio': row['payment_ratio'],
            }
            for row in self.ledger_rows
        ]
        result = self._run([
            ['20000', '0', 'DHT-261733T', '美元', '1#', ''],
        ])
        by_ladder = {row['ladder_no']: row for row in result['results']}
        second = by_ladder['DHT-261733T/2#']
        self.assertEqual(second['write_ratio'], 1.0)
        self.assertEqual(second['status'], 'calculated')
        self.assertIn('原始比例 0.00%', second['message'])

    def test_repeated_calculation_is_idempotent(self):
        b_rows = [
            ['9190', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['7990', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['4260', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9820', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9090', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9140', '10', 'DHT-261733T', '美元', '1#-3#', ''],
            ['9040', '10', 'DHT-261733T', '美元', '1#-3#', ''],
        ]
        first = self._run(b_rows)
        second = self._run(b_rows)
        first_values = [
            (row['ladder_no'], row['write_ratio'], row['calculated_ratio'], row['message'])
            for row in first['results']
        ]
        second_values = [
            (row['ladder_no'], row['write_ratio'], row['calculated_ratio'], row['message'])
            for row in second['results']
        ]
        self.assertEqual(first_values, second_values)


if __name__ == '__main__':
    unittest.main()
