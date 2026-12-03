"""Guards against tests that only pass on the date they were written.

PurchaseSaleAccountingTests once set self.today to a fixed May 2026 date. The tests it
inherits from AccountingTests and UmbrellaHTTPTests talk to a server that reads the real
UTC date, so two of them started failing once May had passed. These checks need no
database: they read the test sources and the scenario constants.
"""
import ast
import unittest
from datetime import date
from pathlib import Path

from tests_integration import accounting_purchase_sale_flow as scenario

HERE = Path(__file__).resolve().parent
FILES = sorted(p for p in HERE.glob("*.py") if p.name != Path(__file__).name)


def parse(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def today_assignments(tree):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (isinstance(target, ast.Attribute) and target.attr == "today"
                        and isinstance(target.value, ast.Name) and target.value.id == "self"):
                    found.append(node)
    return found


def class_node(tree, name):
    return next(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name == name)


class ClockIndependenceTests(unittest.TestCase):
    def test_sources_are_found(self):
        self.assertTrue(any(p.name == "test_umbrella_workflow.py" for p in FILES))

    def test_only_the_umbrella_base_class_sets_self_today(self):
        for path in FILES:
            with self.subTest(file=path.name):
                count = len(today_assignments(parse(path)))
                self.assertEqual(count, 1 if path.name == "test_umbrella_workflow.py" else 0)

    def test_umbrella_base_takes_today_from_the_utc_clock(self):
        (node,) = today_assignments(parse(HERE / "test_umbrella_workflow.py"))
        self.assertIn("now", ast.dump(node.value))
        self.assertIn("timezone", ast.dump(node.value))

    def test_purchase_sale_setup_does_not_assign_today(self):
        tree = parse(HERE / "test_accounting_purchase_sale.py")
        self.assertEqual(today_assignments(class_node(tree, "PurchaseSaleAccountingTests")), [])

    def test_purchase_sale_logistics_date_comes_from_the_utc_clock(self):
        tree = parse(HERE / "test_accounting_purchase_sale.py")
        setup = next(n for n in class_node(tree, "PurchaseSaleAccountingTests").body
                     if isinstance(n, ast.FunctionDef) and n.name == "setUp")
        dump = ast.dump(setup)
        self.assertIn("logistics_today", dump)
        self.assertIn("now", dump)

    def test_inherited_tests_that_broke_still_run_in_the_subclass(self):
        from tests_integration.test_accounting_purchase_sale import PurchaseSaleAccountingTests as T
        self.assertTrue(hasattr(T, "test_complete_purchase_delivery_shipping_and_isolation"))
        self.assertTrue(hasattr(T, "test_payment_timeliness_uses_actual_partial_payment_dates_and_raw_denominators"))

    def test_no_test_file_hardcodes_a_calendar_date_outside_the_scenario_module(self):
        for path in FILES:
            if path.name == "accounting_purchase_sale_flow.py":
                continue
            with self.subTest(file=path.name):
                for node in ast.walk(parse(path)):
                    if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("date", "datetime"):
                        args = [a.value for a in node.args[:1] if isinstance(a, ast.Constant)]
                        self.assertFalse(args and isinstance(args[0], int) and args[0] > 1999,
                                         f"{path.name}:{node.lineno} builds a fixed date")

    def test_scenario_dates_are_dates(self):
        for name in ("OPEN_DATE", "BILL_POST", "PAY_A", "PAY_B", "INVOICE_ISSUE", "INV_PAY_A", "INV_PAY_B", "COGS_DATE", "PERIOD_END"):
            with self.subTest(name=name):
                self.assertIsInstance(getattr(scenario, name), date)

    def test_scenario_dates_are_in_story_order(self):
        s = scenario
        ordered = [s.OPEN_DATE, s.BILL_POST, s.PAY_A, s.PAY_B, s.INVOICE_ISSUE, s.INV_PAY_A, s.INV_PAY_B, s.COGS_DATE, s.PERIOD_END]
        self.assertEqual(ordered, sorted(ordered))

    def test_scenario_stays_inside_one_reporting_month(self):
        s = scenario
        self.assertEqual((s.OPEN_DATE.year, s.OPEN_DATE.month), (s.PERIOD_END.year, s.PERIOD_END.month))

    def test_timeliness_test_builds_dates_from_self_today(self):
        tree = parse(HERE / "test_accounting.py")
        fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                  and n.name == "test_payment_timeliness_uses_actual_partial_payment_dates_and_raw_denominators")
        dump = ast.dump(fn)
        self.assertIn("today", dump)
        self.assertNotIn("date(2026", ast.unparse(fn))

    def test_only_the_scenario_module_names_a_2026_calendar_date(self):
        offenders = [p.name for p in FILES if p.name != "accounting_purchase_sale_flow.py"
                     and ("date(2026" in p.read_text(encoding="utf-8") or "datetime(2026" in p.read_text(encoding="utf-8"))]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
