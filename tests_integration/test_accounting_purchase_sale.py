"""Purchase/sale accounting walkthrough and logistics non-posting proof (PostgreSQL HTTP)."""
import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from tests_integration import accounting_purchase_sale_flow as scenario
from tests_integration import test_accounting as acct

OPS_ROOT = Path(__file__).resolve().parents[1] / "operations_nerd"


class PurchaseSaleAccountingTests(acct.AccountingTests):
    def setUp(self):
        super().setUp()
        self.logistics_today = datetime.now(timezone.utc).date()
        self.deadline = (self.logistics_today + timedelta(days=10)).isoformat()
        self.response(
            self.owner.patch(
                f"{self.base}/records/{self.entities['Order line']['key']}/{self.order_line['id']}",
                json={"values": {self.fields["Order line"]["Required by"]: self.deadline}},
            )
        )
        self.map_cash_fund(self.general)
        self.journal_count = lambda: len(self.finance()["journal"])

    def _lines(self, entry_index: int):
        report = self.finance()
        return scenario.journal_lines_for_step(report["journal"], entry_index)

    def test_accounting_enable_leaves_empty_ledger_until_explicit_commands(self):
        self.assertEqual(self.journal_count(), 0)
        self.assertEqual(self.fixture.scalar(self.bid, "SELECT count(*) FROM accounting.documents"), 0)
        self.assertEqual(self.fixture.scalar(self.bid, "SELECT count(*) FROM accounting.payments"), 0)

    def test_wiring_logistics_does_not_reference_accounting_schema(self):
        offenders = []
        for root in (OPS_ROOT / "modules" / "logistics", OPS_ROOT / "umbrella" / "logistics_adapter.py"):
            paths = [root] if root.is_file() else root.rglob("*.py")
            for path in paths:
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) and "accounting." in node.value.lower():
                        offenders.append(f"{path.relative_to(OPS_ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [])
        guide = (OPS_ROOT / "umbrella" / "support.py").read_text(encoding="utf-8")
        self.assertIn("Purchases, receipts and shipments do not create or pay Accounting documents", guide)
        limits = self.finance()["limitations"]
        self.assertIn("automatic inventory costing are not implemented", limits[2])

    def test_logistics_purchase_receipt_dispatch_leaves_accounting_ledger_empty(self):
        """Requires LF migration bytes (see logistics migrate source-checksums)."""
        proposed = self.response(
            self.owner.post(self.base + "/nerds/logistics/proposals", json={"base_version": self.toy["current_version"], "bindings": self.bindings}),
            201,
        )
        approve = self.owner.post(self.base + f"/nerds/logistics/proposals/{proposed['id']}/approve", json={})
        if approve.status_code == 422 and "checksum" in approve.text:
            self.skipTest("Logistics enable blocked by pinned migration checksum on this checkout (use an LF worktree)")
        self.response(approve, 200)
        self.response(self.owner.post(self.base + "/logistics/commands/sync_records", json={"idempotency_key": "acct-sale-sync"}))
        before = self.journal_count()
        po, line, allocation, demand, _item, _location = self._logistics_purchase_approved()
        self.assertEqual(self.journal_count(), before)
        self._receive_partial(po, line, allocation, demand, 4, "DELIVERY-4")
        self.assertEqual(self.journal_count(), before)
        first_receipt = self._receive_partial(po, line, allocation, demand, 4, "DELIVERY-4")
        last_receipt = self._receive_partial(po, line, allocation, demand, 6, "DELIVERY-6")
        self.assertEqual(self.journal_count(), before)
        self._dispatch_partial(
            demand,
            [
                (first_receipt["lines"][0]["reservations"][0]["reservation_id"], 4),
                (last_receipt["lines"][0]["reservations"][0]["reservation_id"], 6),
            ],
        )
        self.assertEqual(self.journal_count(), before)
        self.assertEqual(self.fixture.scalar(self.bid, "SELECT count(*) FROM accounting.documents"), 0)
        self.assertEqual(self.fixture.scalar(self.bid, "SELECT count(*) FROM accounting.journal_entries"), before)

    def test_purchase_and_sale_explicit_accounting_figures(self):
        steps = scenario.run_accounting_scenario(
            self.accounting,
            self.finance,
            accounts=self.accounts,
            supplier_id=self.supplier["id"],
            customer_id=self.customer["id"],
            map_cash=lambda: self.map_cash_fund(self.general),
        )
        self.assertEqual(len(steps), 8)
        self._assert_opening(steps[0])
        self._assert_bill_posted(steps[1])
        self._assert_after_bill_payments(steps[3])
        self._assert_invoice_posted(steps[4])
        self._assert_after_sale_and_cogs(steps[7])
        report = self.finance()
        tb = report["trial_balance"]
        self.assertEqual(tb["total_debits_minor"], tb["total_credits_minor"])
        bs = report["balance_sheet"]
        self.assertEqual(bs["assets_minor"], bs["liabilities_minor"] + bs["equity_and_current_profit_minor"])
        pl = report["income_statement"]
        self.assertEqual((pl["income_minor"], pl["expense_minor"], pl["profit_minor"]), (scenario.INVOICE_TOTAL, scenario.BILL_TOTAL, 3_950))
        from modules.accounting import basics as pg_basics
        with psycopg.connect(self.fixture.business_url(self.bid), autocommit=True, row_factory=dict_row) as conn:
            conn.execute("SET search_path TO accounting, core, public")
            cflow = pg_basics.cash_flow_statement(conn, scenario.OPEN_DATE.isoformat(), scenario.PERIOD_END.isoformat())
            exp = pg_basics.expense_report(conn, scenario.OPEN_DATE.isoformat(), scenario.PERIOD_END.isoformat())
        self.assertEqual(
            (cflow["cash_in_minor"], cflow["cash_out_minor"], cflow["net_cash_minor"], cflow["ending_cash_minor"]),
            (59_000, 5_050, 53_950, 53_950),
        )
        self.assertEqual(exp["total_minor"], scenario.BILL_TOTAL)

    def test_refuse_overpayment_and_cash_negative_on_bill_payment(self):
        self.map_cash_fund(self.general)
        self.journal(
            [
                {"account_id": self.accounts["1000"], "debit_minor": 2_000},
                {"account_id": self.accounts["3000"], "credit_minor": 2_000},
            ],
            dated=scenario.OPEN_DATE.isoformat(),
            key="small-opening",
        )
        bill = self.accounting(
            "create_bill",
            {
                "number": "BILL-REFUSE",
                "party_record_id": self.supplier["id"],
                "issue_date": scenario.BILL_POST.isoformat(),
                "due_date": scenario.BILL_POST.isoformat(),
                "currency": "USD",
                "lines": [
                    {
                        "description": "Stock",
                        "quantity": scenario.QTY,
                        "unit_price_minor": scenario.UNIT_COST,
                        "account_id": self.accounts["1200"],
                    }
                ],
            },
        )
        posted = self.accounting("post_bill", {"document_id": bill["id"]})
        self.accounting(
            "record_bill_payment",
            {
                "document_id": posted["id"],
                "amount_minor": scenario.BILL_TOTAL + 1,
                "cash_account_id": self.accounts["1000"],
                "payment_date": scenario.PAY_A.isoformat(),
            },
            expected=409,
        )
        self.accounting(
            "record_bill_payment",
            {
                "document_id": posted["id"],
                "amount_minor": 3_000,
                "cash_account_id": self.accounts["1000"],
                "payment_date": scenario.PAY_A.isoformat(),
            },
            expected=422,
        )

    def test_unpaid_posted_invoice_and_void_draft_bill(self):
        inv = self.accounting(
            "create_invoice",
            {
                "number": "INV-UNPAID",
                "party_record_id": self.customer["id"],
                "issue_date": scenario.INVOICE_ISSUE.isoformat(),
                "due_date": scenario.INVOICE_DUE.isoformat(),
                "currency": "USD",
                "lines": [
                    {
                        "description": "Toys",
                        "quantity": 1,
                        "unit_price_minor": 1_500,
                        "account_id": self.accounts["4000"],
                    }
                ],
            },
        )
        self.accounting("post_invoice", {"document_id": inv["id"]})
        report = self.finance()
        cash_before = next(a["balance_minor"] for a in report["accounts"] if a["code"] == "1000")
        self.assertEqual(report["ar_aging"]["total_minor"], 1_500)
        self.assertEqual(report["income_statement"]["income_minor"], 1_500)
        self.assertEqual(cash_before, 0)
        draft = self.accounting(
            "create_bill",
            {
                "number": "VOID-ME",
                "party_record_id": self.supplier["id"],
                "issue_date": scenario.BILL_POST.isoformat(),
                "due_date": scenario.BILL_POST.isoformat(),
                "currency": "USD",
                "lines": [
                    {
                        "description": "Mistake",
                        "quantity": 1,
                        "unit_price_minor": 100,
                        "account_id": self.accounts["5000"],
                    }
                ],
            },
        )
        self.accounting("void_bill", {"document_id": draft["id"], "entry_date": scenario.BILL_POST.isoformat(), "reason": "Entered twice"})
        self.assertEqual(self.finance()["ap_aging"]["total_minor"], 0)

    def _assert_opening(self, step: scenario.StepSnapshot):
        lines = self._lines(0)
        self.assertEqual(
            sorted((l["code"], l["debit_minor"], l["credit_minor"]) for l in lines),
            [("1000", scenario.OPENING_MINOR, 0), ("3000", 0, scenario.OPENING_MINOR)],
        )
        self.assertEqual(step.journal[0]["entry_date"], scenario.OPEN_DATE.isoformat())
        self.assertEqual((step.cash, step.ap_total, step.ar_total, step.inventory), (scenario.OPENING_MINOR, 0, 0, 0))

    def _assert_bill_posted(self, step: scenario.StepSnapshot):
        lines = self._lines(1)
        self.assertEqual(
            sorted((l["code"], l["debit_minor"], l["credit_minor"]) for l in lines),
            [("1200", scenario.BILL_TOTAL, 0), ("2000", 0, scenario.BILL_TOTAL)],
        )
        self.assertEqual(step.journal[1]["source"], "bill")
        self.assertEqual((step.ap_total, step.cash, step.inventory), (scenario.BILL_TOTAL, scenario.OPENING_MINOR, scenario.BILL_TOTAL))

    def _assert_after_bill_payments(self, step: scenario.StepSnapshot):
        pay_a = self._lines(2)
        self.assertEqual(
            sorted((l["code"], l["debit_minor"], l["credit_minor"]) for l in pay_a),
            [("1000", 0, scenario.PAY_BILL_A), ("2000", scenario.PAY_BILL_A, 0)],
        )
        self.assertEqual(self._lines(3)[0]["entry_date"], scenario.PAY_B.isoformat())
        self.assertEqual(
            (step.ap_total, step.cash, step.inventory),
            (0, scenario.OPENING_MINOR - scenario.BILL_TOTAL, scenario.BILL_TOTAL),
        )

    def _assert_invoice_posted(self, step: scenario.StepSnapshot):
        lines = self._lines(4)
        self.assertEqual(
            sorted((l["code"], l["debit_minor"], l["credit_minor"]) for l in lines),
            [("1100", scenario.INVOICE_TOTAL, 0), ("4000", 0, scenario.INVOICE_TOTAL)],
        )
        self.assertEqual((step.ar_total, step.revenue, step.cash), (scenario.INVOICE_TOTAL, scenario.INVOICE_TOTAL, 44_950))

    def _assert_after_sale_and_cogs(self, step: scenario.StepSnapshot):
        cogs_lines = self._lines(7)
        self.assertEqual(
            sorted((l["code"], l["debit_minor"], l["credit_minor"]) for l in cogs_lines),
            [("1200", 0, scenario.BILL_TOTAL), ("5100", scenario.BILL_TOTAL, 0)],
        )
        self.assertEqual(
            (step.ar_total, step.ap_total, step.cash, step.inventory, step.cogs, step.revenue),
            (0, 0, 53_950, 0, scenario.BILL_TOTAL, scenario.INVOICE_TOTAL),
        )

    def _logistics_purchase_approved(self):
        from uuid import uuid4
        self.response(
            self.owner.post(self.base + f"/logistics/orders/{self.order['id']}/submit", json={"idempotency_key": "acct-po-submit"})
        )
        workspace = self.response(self.owner.get(self.base + "/logistics/workspace"))
        demand = workspace["demands"][0]
        supplier = next(r["id"] for r in workspace["references"] if r["kind"] == "supplier" and r["snapshot"]["name"] == "Toy Supplier")
        item = next(r["id"] for r in workspace["references"] if r["kind"] == "item")
        location = next(r["id"] for r in workspace["references"] if r["kind"] == "location")
        quote = self.logistics_cmd(
            "create_quote",
            {
                "supplier_id": supplier,
                "item_id": item,
                "quantity_priced": scenario.QTY,
                "capacity_quantity": scenario.QTY,
                "price_minor": scenario.UNIT_COST,
                "pricing_kind": "unit",
                "currency": "USD",
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                "expected_date": self.logistics_today.isoformat(),
                "quote_ref": "QUOTE-DEMO",
            },
        )
        po = self.logistics_cmd("create_purchase_order", {"supplier_id": supplier, "currency": "USD"})
        po_line = self.logistics_cmd("add_purchase_line", {"purchase_order_id": po["id"], "quote_version_id": quote["id"], "quantity": scenario.QTY})
        allocation = self.logistics_cmd(
            "allocate_purchase_line",
            {
                "po_line_id": po_line["id"],
                "demand_line_id": demand["id"],
                "quantity": scenario.QTY,
                "cost_share_minor": scenario.BILL_TOTAL,
            },
        )
        self.logistics_cmd("approve_purchase_order", {"purchase_order_id": po["id"]})
        return po, po_line, allocation, demand, item, location

    def _receive_partial(self, po, line, allocation, demand, quantity, delivery_ref):
        workspace = self.response(self.owner.get(self.base + "/logistics/workspace"))
        item = next(r["id"] for r in workspace["references"] if r["kind"] == "item")
        location = next(r["id"] for r in workspace["references"] if r["kind"] == "location")
        payload = {
            "delivery_ref": delivery_ref,
            "received_on": self.logistics_today.isoformat(),
            "lines": [
                {
                    "po_line_id": line["id"],
                    "item_id": item,
                    "location_id": location,
                    "quantity": quantity,
                    "allocations": [
                        {"purchase_allocation_id": allocation["id"], "demand_line_id": demand["id"], "quantity": quantity}
                    ],
                }
            ],
        }
        return self.logistics_cmd("receive_delivery", payload, key=delivery_ref)

    def _dispatch_partial(self, demand, reservations):
        shipment = self.logistics_cmd("create_shipment", {"shipment_number": "SHIP-DEMO", "order_ref": demand["order_ref"]})
        for reservation_id, quantity in reservations:
            self.logistics_cmd(
                "add_shipment_line",
                {"shipment_id": shipment["shipment_id"], "reservation_id": reservation_id, "quantity": quantity},
            )
        self.logistics_cmd(
            "dispatch",
            {
                "shipment_id": shipment["shipment_id"],
                "carrier": "Demo Carrier",
                "tracking_ref": "TRACK-DEMO",
                "as_of": self.logistics_today.isoformat(),
            },
        )

    def logistics_cmd(self, name, payload, key=None):
        from uuid import uuid4
        body = {**payload, "idempotency_key": key or uuid4().hex}
        return self.response(self.owner.post(self.base + "/logistics/commands/" + name, json=body))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(
        PurchaseSaleAccountingTests(name) for name, method in PurchaseSaleAccountingTests.__dict__.items()
        if name.startswith("test_") and callable(method)
    )


if __name__ == "__main__":
    unittest.main()