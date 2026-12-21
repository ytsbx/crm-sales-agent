from decimal import Decimal as D
from unittest import TestCase
from profit_compare import compare
from supply_profit import review
from test_supply_profit import example


class CompareTest(TestCase):
    def test_original_precision_and_no_second_refund(self):
        r = dict(example(), netSales='15.1234',salesCost='11.1',refund='3.03',gross='4.0234')
        data = compare(r,D('15.1234'),D('11.1'),D('3.03'))
        self.assertEqual(set(data['report']),{'netSales','salesCost','refund','gross'})
        self.assertEqual(data['crm']['gross'],D('4.0234'))
        self.assertEqual(data['conflicts'],[])
        self.assertEqual(data['missing'],[])

    def test_partial_refund(self):
        data = compare(dict(example(),netSales='13.05',refund='57.95'),D(0),None,D(62))
        self.assertEqual(data['missing'],['salesCost','gross'])
        self.assertEqual(data['delta']['netSales'],'13.05')
        self.assertEqual(data['delta']['refund'],'-4.05')
        self.assertIsNone(data['delta']['gross'])

    def test_replacement(self):
        data = compare(dict(example(),refund='0',salesCost='18.80',netSales='21.40',gross='2.60'),D('21.4'),D('37.60'),D(0))
        self.assertEqual(data['conflicts'],['salesCost','gross'])
        self.assertEqual(data['delta']['gross'],'18.80')

    def test_business_scope(self):
        row = dict(example(),type='普通订单')
        self.assertEqual(review(row,offline=True)['type'],'普通订单')
        with self.assertRaises(ValueError):
            review(example(),offline=True)
        with self.assertRaises(ValueError):
            review(row)

    def test_only_requested_channels(self):
        from profit_compare import business_scope
        self.assertFalse(business_scope(0, 0, False))
        self.assertTrue(business_scope(1, 0, False))
        self.assertTrue(business_scope(0, 1, False))
        self.assertTrue(business_scope(0, 0, True))
