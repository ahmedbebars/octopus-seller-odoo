from unittest.mock import patch

from freezegun import freeze_time

from odoo import fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged

from odoo.addons.seller_os_connector.models import seller_os_backend
from odoo.addons.seller_os_connector.models.seller_os_backend import SellerOsBackend


def _order(oid, status="Shipped", lines=None, total=326.0):
    return {"amazon_order_id": oid, "status": status, "purchase_date": "2026-09-20 10:00:00",
            "last_update": "2026-09-21 10:00:00", "total": total, "currency": "EGP",
            "lines": lines if lines is not None else [{"sku": "SKU-1", "asin": "B01", "title": "Widget", "qty": 2, "price": 300.0}]}


def _sale(oid, amount=326.0, day="2026-09-20"):
    return {"external_id": f"{oid}:sale", "kind": "sale", "amount": amount, "date": day, "order_id": oid}


@tagged("post_install", "-at_install")
class TestSellerOsSync(AccountTestInvoicingCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        egp = cls.env.ref("base.EGP")
        egp.active = True
        cls.company_data["company"].currency_id = egp  # Amazon Egypt
        cls.product = cls.env["product.product"].create(
            {"name": "Widget", "default_code": "SKU-1", "type": "consu", "is_storable": True})
        cls.ship = cls.env["product.product"].create({"name": "Amazon Shipping", "type": "service"})
        cls.customer = cls.env["res.partner"].create({"name": "Amazon.eg Customer"})
        cls.clearing = cls.env["account.account"].create(
            {"name": "Amazon clearing", "code": "109901", "account_type": "asset_current", "reconcile": True})
        cls.env.user.write({"group_ids": [(4, cls.env.ref("seller_os_connector.group_seller_os_manager").id)]})
        # api_key is a system-admin field, so the backend is configured with sudo like an admin would
        cls.backend = cls.env["seller.os.backend"].sudo().create({
            "name": "Amazon.eg", "base_url": "http://api:8000", "api_key": "sos_test",
            "partner_id": cls.customer.id, "shipping_product_id": cls.ship.id, "import_orders_since": False,
            "journal_id": cls.company_data["default_journal_misc"].id,
            "sales_account_id": cls.company_data["default_account_revenue"].id,
            "fee_account_id": cls.company_data["default_account_expense"].id,
            "refund_account_id": cls.company_data["default_account_revenue"].id,
            "clearing_account_id": cls.clearing.id,
        }).sudo(False)

    def setUp(self):
        super().setUp()
        self.api = {"orders": [], "transactions": []}  # what the platform answers; every test starts with nothing

    def _fake(self, method, path, params=None, payload=None):
        key = path.rstrip("/").split("/")[-1]
        since = (params or {}).get("posted_after", "")[:10]  # settlements are asked for by Amazon's date
        return {"items": [x for x in self.api.get(key, []) if key != "transactions" or x["date"] >= since], "next_cursor": None}

    def _sync(self):
        with patch.object(SellerOsBackend, "_api_request", lambda s, *a, **k: self._fake(*a, **k)):
            self.backend.action_sync_now()
        # the log is created in a sudo env, so read it fresh instead of through the cached one2many
        return self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], order="id desc", limit=1)

    def _orders(self):
        return self.env["sale.order"].search([("seller_os_backend_id", "=", self.backend.id)])

    def test_order_import_is_idempotent_and_confirmed(self):
        self.api["orders"] = [_order("402-0000001")]
        self._sync()
        self._sync()
        order = self._orders()
        self.assertEqual(len(order), 1)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.client_order_ref, "402-0000001")
        product_line = order.order_line.filtered(lambda l: l.product_id == self.product)
        self.assertEqual(product_line.product_uom_qty, 2)
        self.assertAlmostEqual(product_line.price_unit, 150.0)
        shipping = order.order_line.filtered(lambda l: l.product_id == self.ship)
        self.assertAlmostEqual(shipping.price_unit, 26.0)
        self.assertEqual(str(order.date_order), "2026-09-20 10:00:00")

    def test_amazon_orders_open_in_their_own_list(self):
        """The menu's list shows Amazon's number and status; the usual lists of sales orders stay as they are."""
        action = self.env.ref("seller_os_connector.sale_order_action_amazon")
        own = self.env.ref("seller_os_connector.sale_order_view_list_amazon")
        self.assertEqual(action.views[0], (own.id, "list"))
        self.assertEqual(action.views[1][1], "form")
        self.assertNotEqual(self.env["sale.order"].get_view(view_type="list")["id"], own.id)
        self.assertIn("seller_os_external_id", self.env["sale.order"].get_view(view_type="form")["arch"])

    def test_shipped_delivery_is_validated_even_without_stock(self):
        self.api["orders"] = [_order("402-0000006", status="Unshipped")]
        self._sync()
        order = self._orders()
        self.assertEqual(order.state, "sale")
        self.assertTrue(all(p.state != "done" for p in order.picking_ids))  # option off / not shipped yet
        self.backend.auto_validate_delivery = True
        self._sync()
        self.assertTrue(all(p.state != "done" for p in order.picking_ids))  # still Unshipped at Amazon
        self.api["orders"] = [_order("402-0000006", status="Shipped")]
        log = self._sync()
        self.assertEqual(order.picking_ids.mapped("state"), ["done"])
        self.assertEqual(log.deliveries_validated, 1)
        self.assertLess(self.product.with_context(warehouse_id=order.warehouse_id.id).qty_available, 0)

    def test_auto_invoice_and_settlement_clears_receivable(self):
        self.backend.write({"auto_invoice": True, "auto_validate_delivery": True})
        self.api["orders"] = [_order("402-0000007")]
        self.api["transactions"] = [{"external_id": "t7:sale", "kind": "sale", "amount": 326.0, "date": "2026-09-20", "order_id": "402-0000007"},
                                    {"external_id": "t7:fee", "kind": "fee", "amount": -40.0, "date": "2026-09-20", "order_id": "402-0000007"}]
        log = self._sync()
        order = self._orders()
        invoice = order.invoice_ids
        self.assertEqual((log.state, log.invoices_created), ("success", 1))
        self.assertEqual(invoice.state, "posted")
        self.assertAlmostEqual(invoice.amount_total, 326.0)
        move = self.env["account.move"].search([("seller_os_backend_id", "=", self.backend.id)])
        receivable = self.customer.property_account_receivable_id
        credit = move.line_ids.filtered(lambda l: l.account_id == receivable and l.credit)
        self.assertAlmostEqual(credit.credit, 326.0)   # settlement pays the invoice instead of re-booking revenue
        self.assertEqual(credit.partner_id, self.customer)
        self.assertFalse(move.line_ids.filtered(lambda l: l.account_id == self.backend.sales_account_id and l.credit))

    def _credit_on(self, account):
        moves = self.env["account.move"].search([("seller_os_backend_id", "=", self.backend.id)])
        return sum(moves.line_ids.filtered(lambda l: l.account_id == account).mapped("credit"))

    def test_auto_invoice_switched_on_later_counts_no_sale_twice(self):
        """An order whose settlement is already in the sales account stays without an invoice; the next one gets it."""
        self.api["orders"] = [_order("402-0000011")]
        self.api["transactions"] = [_sale("402-0000011")]
        self._sync()
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 326.0)
        self.backend.write({"auto_invoice": True, "auto_validate_delivery": True})
        self.api["orders"].append(_order("402-0000012"))
        log = self._sync()
        self.assertEqual((log.state, log.invoices_created), ("success", 1))
        by_ref = {o.client_order_ref: o for o in self._orders()}
        self.assertFalse(by_ref["402-0000011"].invoice_ids)
        self.assertEqual(by_ref["402-0000012"].invoice_ids.state, "posted")

    def test_settlement_of_an_order_without_invoice_is_a_sale(self):
        self.backend.write({"auto_invoice": True, "auto_validate_delivery": True})
        self.api["orders"] = [_order("402-0000013")]
        self.api["transactions"] = [_sale("402-0000013"), _sale("402-9999999", 100.0),  # the second never came in
                                    {"external_id": "r13", "kind": "refund", "amount": -326.0, "date": "2026-09-22", "order_id": "402-0000013"}]
        self._sync()
        receivable = self.customer.property_account_receivable_id
        self.assertAlmostEqual(self._credit_on(receivable), 326.0)
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 100.0)
        moves = self.env["account.move"].search([("seller_os_backend_id", "=", self.backend.id)])
        refund = moves.line_ids.filtered(lambda l: "refunds" in (l.name or ""))
        self.assertEqual(refund.account_id, self.backend.refund_account_id)  # no credit note: revenue goes down here
        self.assertAlmostEqual(refund.debit, 326.0)

    def test_an_order_is_invoiced_whole_or_not_yet(self):
        """Goods invoiced once delivered: an invoice with only the shipping would hide the rest of the order for good."""
        self.product.invoice_policy = "delivery"
        self.backend.auto_invoice = True
        self.api["orders"] = [_order("402-0000081")]
        log = self._sync()
        self.assertEqual((log.state, log.invoices_created), ("success", 0))
        self.ship.invoice_policy = "delivery"  # a service nobody marks as delivered by hand
        self.api["orders"].append(_order("402-0000082"))
        self.backend.auto_validate_delivery = True
        self.assertEqual(self._sync().invoices_created, 2)
        self.assertEqual([round(o.invoice_ids.amount_total, 2) for o in self._orders()], [326.0, 326.0])

    def test_a_canceled_invoice_is_not_made_again(self):
        self.backend.write({"auto_invoice": True, "auto_validate_delivery": True})
        self.api["orders"] = [_order("402-0000014")]
        self._sync()
        invoice = self._orders().invoice_ids
        invoice.button_draft()
        invoice.button_cancel()
        log = self._sync()
        self.assertEqual(log.invoices_created, 0)
        self.assertEqual(self._orders().invoice_ids, invoice)

    def test_invoice_date_is_the_day_in_egypt(self):
        self.backend.write({"auto_invoice": True, "auto_validate_delivery": True})
        self.api["orders"] = [{**_order("402-0000015"), "purchase_date": "2026-09-30 22:30:00"}]  # 01:30 on Oct 1 in Cairo
        self._sync()
        self.assertEqual(str(self._orders().invoice_ids.invoice_date), "2026-10-01")
        self.assertEqual(str(self.backend._start_of_day(fields.Date.to_date("2026-10-01"))), "2026-09-30 21:00:00")  # summer
        self.assertEqual(str(self.backend._start_of_day(fields.Date.to_date("2026-12-01"))), "2026-11-30 22:00:00")

    # ---- totals, currency, dates ----
    def test_the_total_is_amazons(self):
        """A discount, and a price that doesn't divide by the quantity: the order's total stays what the buyer paid."""
        three = [{"sku": "SKU-1", "title": "Widget", "qty": 3, "price": 100.0}]
        self.api["orders"] = [_order("402-0000016", total=280.0), _order("402-0000017", lines=three, total=126.0),
                              _order("402-0000018", total=0.0)]  # no total from Amazon yet: the lines count
        self._sync()
        self.assertEqual({o.client_order_ref: round(o.amount_total, 2) for o in self._orders()},
                         {"402-0000016": 280.0, "402-0000017": 126.0, "402-0000018": 300.0})

    def test_an_order_that_failed_comes_back_by_itself(self):
        """A missing setting: Amazon doesn't send the order again, so the next runs read from its date until it is in."""
        self.backend.shipping_product_id = False
        self.api["orders"] = [_order("402-0000019")]
        log = self._sync()
        self.assertEqual((log.state, log.error_count), ("partial", 1))
        self.assertFalse(self._orders())
        self.assertEqual(self.backend.last_order_sync, fields.Datetime.to_datetime("2026-09-21 10:00:00"))
        self.backend.shipping_product_id = self.ship
        self.assertEqual(self._sync().state, "success")
        self.assertEqual(len(self._orders()), 1)
        self.assertGreater(self.backend.last_order_sync, fields.Datetime.to_datetime("2026-09-21 10:00:00"))

    def test_another_currency_stops_the_run(self):
        self.api["orders"] = [{**_order("402-0000020"), "currency": "SAR"}]
        self.api["transactions"] = [_sale("402-0000020")]
        log = self._sync()
        self.assertEqual(log.state, "failed")
        self.assertIn("SAR", log.message)
        self.assertFalse(self._orders())
        self.assertFalse(self.env["seller.os.transaction"].search([("backend_id", "=", self.backend.id)]))
        self.backend.import_orders_since = "2026-09-21"  # the order is older than the start, its settlement isn't
        self.api["transactions"] = [_sale("402-0000020", day="2026-09-22")]
        self.assertEqual(self._sync().state, "failed")
        self.assertFalse(self.env["seller.os.transaction"].search([("backend_id", "=", self.backend.id)]))

    def test_the_customers_pricelist_does_not_change_the_currency(self):
        self.customer.property_product_pricelist = self.env["product.pricelist"].create(
            {"name": "Dollars", "currency_id": self.env.ref("base.USD").id})
        self.api["orders"] = [_order("402-0000021")]
        self._sync()
        self.assertEqual(self._orders().currency_id, self.env.ref("base.EGP"))
        self.assertAlmostEqual(self._orders().amount_total, 326.0)

    def test_starts_from_today_and_an_earlier_day_brings_the_rest(self):
        self.assertEqual(self.env["seller.os.backend"].default_get(["import_orders_since"])["import_orders_since"],
                         fields.Date.context_today(self.backend))
        self.backend.import_orders_since = "2026-09-21"
        self.api["orders"] = [_order("402-0000022")]  # bought on the 20th
        self.api["transactions"] = [_sale("402-0000022")]
        self._sync()
        self.assertFalse(self._orders())
        self.assertFalse(self.env["seller.os.transaction"].search([("backend_id", "=", self.backend.id)]))
        self.assertTrue(self.backend.last_order_sync and self.backend.last_finance_sync)
        self.backend.import_orders_since = "2026-09-20"
        self.assertFalse(self.backend.last_order_sync or self.backend.last_finance_sync)
        self._sync()
        self.assertEqual(len(self._orders()), 1)
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 326.0)
        self.backend.import_orders_since = "2026-10-01"  # a later day: what is already here is still kept up to date
        self.api["orders"] = [_order("402-0000022", status="Canceled", total=0.0), _order("402-0000024")]
        self._sync()
        self.assertEqual(self._orders().mapped("state"), ["cancel"])

    # ---- long and broken runs ----
    def test_a_run_out_of_time_goes_on_where_it_stopped(self):
        pages = {None: ([_order("402-0000041")], "c2"), "c2": ([_order("402-0000042")], "c3"), "c3": ([_order("402-0000043")], None)}
        asked = []

        def fake(backend, method, path, params=None, payload=None):
            if not path.endswith("/orders"):
                return {"items": [], "next_cursor": None}
            asked.append((params or {}).get("cursor"))
            items, following = pages[(params or {}).get("cursor")]
            return {"items": items, "next_cursor": following}
        with patch.object(SellerOsBackend, "_api_request", fake), patch.object(seller_os_backend, "RUN_SECONDS", -1):
            answer = self.backend.action_sync_now()
            self.assertEqual(answer["tag"], "display_notification")
            self.assertEqual((asked, len(self._orders())), ([None], 1))
            self.assertEqual((self.backend.orders_cursor, self.backend.last_order_sync), ("c2", False))
            log = self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], limit=1)
            self.assertEqual(log.state, "more")
            self.backend.action_sync_now()
            self.backend.action_sync_now()
        self.assertEqual((asked, len(self._orders())), ([None, "c2", "c3"], 3))
        self.assertTrue(self.backend.last_order_sync)
        self.assertFalse(self.backend.orders_cursor)

    def test_a_page_that_only_fails_is_passed(self):
        """Out of time in the middle of 30 orders that can't come in: the next run must not start with them again."""
        self.backend.shipping_product_id = False
        bad = [_order(f"402-00006{n:02d}") for n in range(30)]

        def fake(backend, method, path, params=None, payload=None):
            return {"items": bad, "next_cursor": "c2"}
        with patch.object(SellerOsBackend, "_api_request", fake), patch.object(seller_os_backend, "RUN_SECONDS", -1):
            self.backend.action_sync_now()
        self.assertFalse(self._orders())
        self.assertEqual(self.backend.orders_cursor, "c2")

    def test_a_run_that_was_cut_off_does_not_stay_running(self):
        cut = self.env["seller.os.sync.log"].sudo().create({"backend_id": self.backend.id})
        self.assertEqual(cut.state, "running")
        self.assertEqual(self._sync().state, "success")
        self.assertEqual(cut.state, "more")

    def test_a_sku_mapped_during_a_long_import_forgets_no_failed_order(self):
        """Mapping starts the reading again from the order that waited; one that failed before it must still come."""
        self.backend.write({"orders_cursor": "c9", "orders_run_start": "2026-09-20 10:00:00",
                            "orders_retry_from": "2026-09-05 10:00:00", "orders_waiting_from": "2026-09-10 10:00:00"})
        asked = []

        def fake(backend, method, path, params=None, payload=None):
            if path.endswith("/orders"):
                asked.append(dict(params or {}))
            return {"items": [], "next_cursor": None}
        with patch.object(SellerOsBackend, "_api_request", fake):
            self.backend.action_sync_now()  # first the import that is under way is finished
            self.backend.action_sync_now()
        self.assertEqual(asked, [{"cursor": "c9"}, {"updated_after": "2026-09-05 09:50:00"}])

    def _sync_changed_since(self, changed):
        """As the platform does: only orders it stored or changed after the moment asked for. {order: moment}"""
        def fake(backend, method, path, params=None, payload=None):
            answer = self._fake(method, path, params, payload)
            if path.endswith("/orders"):
                since = (params or {}).get("updated_after", "")
                answer["items"] = [o for o in answer["items"] if changed[o["amazon_order_id"]] >= since]
            return answer
        with patch.object(SellerOsBackend, "_api_request", fake):
            self.backend.action_sync_now()

    def test_an_earlier_day_and_a_mapped_sku_bring_everything(self):
        """The start was moved back and a SKU mapped before the next run: older orders must not be passed over."""
        self.backend.import_orders_since = "2026-09-15"
        late = [{"sku": "LATE", "title": "Later", "qty": 1, "price": 326.0}]
        self.api["orders"] = [{**_order("402-0000061"), "purchase_date": "2026-08-10 10:00:00"}, _order("402-0000062", lines=late)]
        changed = {"402-0000061": "2026-09-14 08:00:00", "402-0000062": "2026-09-21 10:05:00"}
        self._sync_changed_since(changed)
        self.assertFalse(self._orders())
        self.backend.import_orders_since = "2026-08-01"
        self.env["seller.os.product.map"].search([("backend_id", "=", self.backend.id), ("sku", "=", "LATE")]).product_id = self.product
        self._sync_changed_since(changed)
        self.assertEqual(set(self._orders().mapped("client_order_ref")), set(changed))

    def test_a_product_made_during_a_run_brings_the_waiting_order(self):
        new = [{"sku": "NEW-9", "title": "New", "qty": 1, "price": 326.0}]
        self.api["orders"] = [_order("402-0000063", lines=new)]
        changed = {"402-0000063": "2026-09-21 10:05:00", "402-0000064": "9999"}  # the second is new every time
        self._sync_changed_since(changed)
        self.assertFalse(self._orders())
        self.backend.auto_create_product = True
        self.api["orders"].append(_order("402-0000064", lines=new))
        self._sync_changed_since(changed)
        self.assertEqual(self._orders().mapped("client_order_ref"), ["402-0000064"])
        self._sync_changed_since(changed)
        self.assertEqual(set(self._orders().mapped("client_order_ref")), set(changed))

    def test_settlements_out_of_time_are_booked_once_they_are_all_in(self):
        pages = {None: ([_sale("402-51", 10.0)], "p2"), "p2": ([_sale("402-52", 20.0)], None)}

        def fake(backend, method, path, params=None, payload=None):
            if path.endswith("/orders"):
                return {"items": [], "next_cursor": None}
            items, following = pages[(params or {}).get("cursor")]
            return {"items": items, "next_cursor": following}
        Move = self.env["account.move"]
        with patch.object(SellerOsBackend, "_api_request", fake), patch.object(seller_os_backend, "RUN_SECONDS", -1):
            self.backend.action_sync_now()
            self.assertFalse(Move.search([("seller_os_backend_id", "=", self.backend.id)]))
            self.backend.action_sync_now()
        self.assertEqual(len(Move.search([("seller_os_backend_id", "=", self.backend.id)])), 1)  # one entry for the day
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 30.0)

    def test_one_broken_backend_does_not_stop_the_others(self):
        other = self.backend.sudo().copy({"name": "Second", "api_key": "sos_two"})
        self.backend.last_run = "2026-09-01 00:00:00"
        other.last_run = "2026-09-02 00:00:00"  # the broken one runs first

        def fake(backend, method, path, params=None, payload=None):
            if backend.id == self.backend.id:
                raise RuntimeError("not expected")
            return {"items": [], "next_cursor": None}
        with patch.object(SellerOsBackend, "_api_request", fake), self.assertLogs(seller_os_backend.__name__, "ERROR"), \
                patch.object(type(self.env["ir.cron"]), "_commit_progress", lambda self, processed=0, remaining=None, **kw: 1):
            self.env["seller.os.backend"]._cron_sync_all()
        Log = self.env["seller.os.sync.log"]
        self.assertEqual(Log.search([("backend_id", "=", self.backend.id)], limit=1).state, "failed")
        self.assertEqual(Log.search([("backend_id", "=", other.id)], limit=1).state, "success")

    def test_a_used_backend_is_archived_not_deleted(self):
        self.api["orders"] = [_order("402-0000023")]
        self._sync()
        with self.assertRaises(UserError):
            self.backend.sudo().unlink()
        self.backend.sudo().copy({"name": "Unused"}).unlink()

    def test_cancel_after_import(self):
        self.api["orders"] = [_order("402-0000002")]
        self._sync()
        self.api["orders"] = [_order("402-0000002", status="Canceled")]
        self._sync()
        self.assertEqual(self._orders().state, "cancel")

    def test_canceled_before_first_sight_is_skipped(self):
        self.api["orders"] = [_order("402-0000003", status="Canceled")]
        self._sync()
        self.assertFalse(self._orders())

    def test_unknown_sku_is_reported_not_imported(self):
        self.api["orders"] = [_order("402-0000004", lines=[{"sku": "NOPE", "qty": 1, "price": 10.0}], total=10.0)]
        log = self._sync()
        self.assertFalse(self._orders())
        self.assertEqual(log.state, "partial")
        issue = self.env["seller.os.product.map"].search([("backend_id", "=", self.backend.id), ("sku", "=", "NOPE")])
        self.assertEqual(issue.state, "unmatched")
        issue.product_id = self.product  # user resolves the mapping, next sync imports it
        self._sync()
        self.assertEqual(len(self._orders()), 1)

    def test_a_mapped_sku_brings_its_waiting_orders_back(self):
        """An order left out for an unknown SKU isn't updated again by Amazon: mapping the SKU must fetch it."""
        self.api["orders"] = [_order("402-0000031", lines=[{"sku": "LATE", "title": "Later", "qty": 1, "price": 50.0}], total=50.0)]
        self._sync()
        self.assertFalse(self._orders())
        self.assertEqual(self.backend.orders_waiting_from, fields.Datetime.to_datetime("2026-09-21 10:00:00"))
        mapping = self.env["seller.os.product.map"].search([("backend_id", "=", self.backend.id), ("sku", "=", "LATE")])
        mapping.product_id = self.product
        self.assertEqual(self.backend.orders_retry_from, fields.Datetime.to_datetime("2026-09-21 10:00:00"))
        self.assertFalse(self.backend.orders_waiting_from)
        self._sync()
        self.assertEqual(self._orders().order_line.product_id, self.product)
        self.assertFalse(self.backend.orders_waiting_from)

    def test_a_product_with_the_sku_settles_the_issue_by_itself(self):
        self.api["orders"] = [_order("402-0000032", lines=[{"sku": "NEW-REF", "title": "New", "qty": 1, "price": 50.0}], total=50.0)]
        self._sync()
        self.assertFalse(self._orders())
        product = self.env["product.product"].create({"name": "New", "default_code": "NEW-REF", "type": "consu"})
        self._sync()
        self.assertEqual(self._orders().order_line.product_id, product)
        self.assertEqual(self.env["seller.os.product.map"].search([("sku", "=", "NEW-REF")]).state, "matched")

    def test_auto_create_product(self):
        self.backend.auto_create_product = True
        self.api["orders"] = [_order("402-0000005", lines=[{"sku": "NEW-1", "title": "New thing", "qty": 1, "price": 99.0}], total=99.0)]
        self._sync()
        product = self.env["product.product"].search([("default_code", "=", "NEW-1")])
        self.assertTrue(product.is_storable)
        self.assertEqual(len(self._orders()), 1)

    def test_finance_booked_once_per_day_and_balanced(self):
        self.api["transactions"] = [
            {"external_id": "t1:sale", "kind": "sale", "amount": 326.0, "date": "2026-09-20", "order_id": "402-1"},
            {"external_id": "t1:fee", "kind": "fee", "amount": -40.5, "date": "2026-09-20", "order_id": "402-1"},
            {"external_id": "r1:refund", "kind": "refund", "amount": -95.0, "date": "2026-09-21"},
        ]
        self._sync()
        self._sync()
        moves = self.env["account.move"].search([("seller_os_backend_id", "=", self.backend.id)])
        self.assertEqual(len(moves), 2)
        self.assertTrue(all(m.state == "posted" for m in moves))
        day1 = moves.filtered(lambda m: str(m.date) == "2026-09-20")
        clearing = day1.line_ids.filtered(lambda l: l.account_id == self.backend.clearing_account_id)
        self.assertAlmostEqual(clearing.debit, 285.5)
        txs = self.env["seller.os.transaction"].search([("backend_id", "=", self.backend.id)])
        self.assertEqual(len(txs), 3)
        # a late transaction for an already-booked day gets its own entry, posted moves stay untouched
        self.api["transactions"].append({"external_id": "t2:fee", "kind": "account_fee", "amount": -10.0, "date": "2026-09-20"})
        self._sync()
        self.assertEqual(self.env["account.move"].search_count([("seller_os_backend_id", "=", self.backend.id)]), 3)

    def test_a_day_is_booked_once_it_is_over(self):
        """Settlements come in all day long: one entry the next morning, not one for every sync."""
        self.api["transactions"] = [_sale("402-1", 10.0)]
        with freeze_time("2026-09-20 18:00:00"):
            self.assertEqual(self._sync().moves_created, 0)
        self.api["transactions"].append(_sale("402-2", 20.0))
        with freeze_time("2026-09-21 05:00:00"):
            self.assertEqual(self._sync().moves_created, 0)
        with freeze_time("2026-09-21 06:00:00"):
            self.assertEqual(self._sync().moves_created, 1)
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 30.0)

    def test_a_day_that_comes_to_zero_is_no_entry(self):
        self.api["transactions"] = [{"external_id": "zero", "kind": "account_fee", "amount": 0.0, "date": "2026-09-20"}]
        self._sync()
        self.assertEqual(self._sync().moves_created, 0)
        self.api["transactions"].append(_sale("402-0000030", 100.0))
        self.assertEqual(self._sync().moves_created, 1)
        self.assertFalse(self.env["seller.os.transaction"].search(
            [("backend_id", "=", self.backend.id), ("move_id", "=", False)]))

    def test_a_deleted_entry_is_booked_again(self):
        """The accountant deleted the first of three entries of a day: its lines get an entry of their own again."""
        Move = self.env["account.move"]
        for n in range(3):
            self.api["transactions"].append(_sale(f"402-9{n}", 10.0))
            self._sync()
        Move.search([("seller_os_backend_id", "=", self.backend.id), ("seller_os_key", "=", "2026-09-20#1")]) \
            .with_context(force_delete=True).unlink()
        self.assertEqual(self._sync().state, "success")
        self.assertEqual(set(Move.search([("seller_os_backend_id", "=", self.backend.id)]).mapped("seller_os_key")),
                         {"2026-09-20#2", "2026-09-20#3", "2026-09-20#4"})
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 30.0)

    def test_settlements_the_service_gets_days_later_come_in(self):
        """A new account, or one whose plan had ended: the service stores the days it missed later, under their own dates."""
        self.backend.import_orders_since = "2026-09-01"
        self._sync()  # nothing there yet
        self._sync()
        self.api["transactions"].append(_sale("402-71", 10.0, day="2026-09-05"))
        self._sync()
        self._sync()  # the service stands still for ten days
        self.api["transactions"] += [_sale("402-72", 20.0, day="2026-09-08"), _sale("402-73", 30.0, day="2026-09-15")]
        self._sync()
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 60.0)

    def test_finance_rereads_rows_stored_late(self):
        """posted_after is Amazon's posted date and the platform can store a row days later: the next sync reads 3 days
        before the newest one again, so a row stored late is still imported, once"""
        self.api["transactions"] = [{"external_id": "l1:sale", "kind": "sale", "amount": 50.0, "date": "2026-09-20"}]
        self._sync()
        self.api["transactions"].append({"external_id": "l2:sale", "kind": "sale", "amount": 20.0, "date": "2026-09-18"})
        asked = []

        def fake(backend, method, path, params=None, payload=None):
            asked.append((path, params or {}))
            return self._fake(method, path, params, payload)
        with patch.object(SellerOsBackend, "_api_request", fake):
            self.backend.action_sync_now()
        since = next(p["posted_after"] for path, p in asked if path.endswith("/transactions"))
        self.assertEqual(since, "2026-09-17 00:00:00")
        txs = self.env["seller.os.transaction"].search([("backend_id", "=", self.backend.id)])
        self.assertEqual(sorted(txs.mapped("external_id")), ["l1:sale", "l2:sale"])

    def test_base_url_requires_https_on_public_hosts(self):
        backend = self.backend.sudo()  # only administrators may change the URL
        with self.assertRaises(ValidationError):
            backend.base_url = "http://example.com"
        backend.base_url = "http://100.64.0.10:8100"  # the shared range VPNs such as Tailscale use

    def test_only_admins_repoint_the_url_and_accounts(self):
        """the admin-only API key is sent to base_url, and the sync posts as superuser into the configured accounts"""
        company = self.backend.company_id
        manager = new_test_user(self.env, login="sos_mgr_url", company_id=company.id,
                                groups="base.group_user,seller_os_connector.group_seller_os_manager")
        backend = self.backend.with_user(manager)
        with self.assertRaises(AccessError):
            backend.base_url = "https://attacker.example"
        with self.assertRaises(AccessError):
            backend.clearing_account_id = self.company_data["default_account_expense"]
        backend.auto_create_product = True  # the other settings stay with the manager
        Backend = self.env["seller.os.backend"].with_user(manager).with_company(company)
        vals = {"name": "Second store", "partner_id": self.customer.id, "shipping_product_id": self.ship.id}
        with self.assertRaises(AccessError):
            Backend.create({**vals, "base_url": "https://attacker.example"})
        journal = self.company_data["default_journal_misc"].id
        for name, value in (("base_url", "https://attacker.example"), ("journal_id", journal)):
            with self.assertRaises(AccessError):  # not through a default in the context either
                Backend.with_context(**{f"default_{name}": value}).create({**vals, "name": name})
        # a new record's form sends every field: our own address, and the accounts he left empty
        vals.update({"journal_id": False, "sales_account_id": False, "book_finance": False})
        self.assertEqual(Backend.create({**vals, "base_url": Backend.default_get(["base_url"])["base_url"]}).base_url,
                         "https://seller.octopus-networks.com")
        admin = new_test_user(self.env, login="sos_admin_url", company_id=company.id,
                              groups="base.group_system,seller_os_connector.group_seller_os_manager")
        self.backend.with_user(admin).base_url = "https://seller-os.example"
        self.assertEqual(self.backend.base_url, "https://seller-os.example")

    def test_manager_cannot_read_api_key(self):
        manager = new_test_user(self.env, login="sos_mgr",
                                groups="base.group_user,seller_os_connector.group_seller_os_manager")
        with self.assertRaises(AccessError):
            self.backend.with_user(manager).api_key  # noqa: B018

    def test_cron_reports_no_remaining_work_when_done(self):
        """remaining > 0 after the last backend made the cron runner loop the job ~200 times a minute"""
        Backend = self.env["seller.os.backend"]
        calls = []
        with patch.object(SellerOsBackend, "_sync_all", lambda self, deadline=None: True), \
                patch.object(type(self.env["ir.cron"]), "_commit_progress",
                             lambda self, processed=0, remaining=None, **kw: calls.append(remaining) or 1):
            Backend._cron_sync_all()
        self.assertTrue(calls)
        self.assertEqual(calls[-1], 0)

    # ------------------------------------------------------------------ stock at Amazon (FBA)
    def _fba_warehouse(self):
        warehouse = self.env["stock.warehouse"].sudo().create(
            {"name": "Amazon FBA", "code": "FBA", "company_id": self.backend.company_id.id})
        self.backend.fba_warehouse_id = warehouse.sudo(False)
        return warehouse.sudo(False)

    def _sync_fba(self, *items, read_at="2026-09-25 08:00:00"):
        """A sync in which Amazon's warehouses hold these units: (sku, sellable, reserved)."""
        rows = [{"sku": sku, "asin": "B01", "title": sku, "sellable": sellable, "reserved": reserved, "inbound": 0, "damaged": 0}
                for sku, sellable, reserved in items]
        fake = self._fake

        def answer(backend, method, path, params=None, payload=None):
            if path.endswith("/fba-stock"):
                self.assertEqual(params, {"currency": "EGP"})
                return {"read_at": read_at, "items": rows}
            return fake(method, path, params, payload)
        with patch.object(SellerOsBackend, "_api_request", answer):
            self.backend.action_sync_now()
        self.env.invalidate_all()
        return self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], order="id desc", limit=1)

    def _fba(self, sku="SKU-1"):
        return self.env["seller.os.fba.stock"].search([("backend_id", "=", self.backend.id), ("sku", "=", sku)])

    def _on_hand(self, warehouse):
        return self.product.with_context(warehouse_id=warehouse.id).qty_available

    def _stock_admin(self):
        self.env.user.write({"group_ids": [(4, self.env.ref("stock.group_stock_manager").id)]})

    def _fba_order(self, oid, status="Shipped", last_update="2026-09-21 10:00:00"):
        return {**_order(oid, status), "fulfillment_channel": "AFN", "last_update": last_update}

    def test_without_an_fba_warehouse_nothing_changes(self):
        own = self.env["stock.warehouse"].search([("company_id", "=", self.backend.company_id.id)], limit=1)
        self.backend.warehouse_id = own
        self.api["orders"] = [self._fba_order("402-0000201")]
        log = self._sync_fba(("SKU-1", 5, 0))
        order = self._orders()
        self.assertEqual((log.state, order.warehouse_id, order.seller_os_fba), ("success", own, True))
        self.assertNotIn("done", order.picking_ids.mapped("state"))  # the option is off, as before
        self.assertEqual((self._fba().at_amazon, self._fba().difference, self._fba().is_different), (5, 0, False))
        self.assertEqual(self._on_hand(own), 0)

    def test_orders_amazon_ships_leave_from_its_own_warehouse(self):
        own = self.env["stock.warehouse"].search([("company_id", "=", self.backend.company_id.id)], limit=1)
        self.backend.warehouse_id = own
        fba = self._fba_warehouse()
        self.api["orders"] = [self._fba_order("402-0000202"), {**_order("402-0000203"), "fulfillment_channel": "MFN"}]
        log = self._sync_fba(("SKU-1", 5, 0))
        by_ref = {o.client_order_ref: o for o in self._orders()}
        self.assertEqual(by_ref["402-0000202"].warehouse_id, fba)
        self.assertEqual(by_ref["402-0000203"].warehouse_id, own)
        self.assertEqual((by_ref["402-0000202"].seller_os_fba, by_ref["402-0000203"].seller_os_fba), (True, False))
        # nobody here hands over what Amazon ships; the seller's own parcel still waits for him
        self.assertEqual(by_ref["402-0000202"].picking_ids.mapped("state"), ["done"])
        self.assertNotIn("done", by_ref["402-0000203"].picking_ids.mapped("state"))
        self.assertEqual((log.deliveries_validated, self._on_hand(fba), self._on_hand(own)), (1, -2, 0))

    def test_an_older_order_stays_in_the_warehouse_it_was_confirmed_in(self):
        own = self.env["stock.warehouse"].search([("company_id", "=", self.backend.company_id.id)], limit=1)
        self.backend.warehouse_id = own
        self.api["orders"] = [self._fba_order("402-0000204", "Unshipped")]
        self._sync()
        self._fba_warehouse()
        self.api["orders"] = [self._fba_order("402-0000204")]
        self._sync_fba()
        self.assertEqual(self._orders().warehouse_id, own)

    def test_amazons_count_is_shown_and_set_only_when_asked(self):
        fba = self._fba_warehouse()
        self._sync_fba(("SKU-1", 8, 3))
        row = self._fba()
        self.assertEqual((row.product_id, row.at_amazon, row.odoo_qty, row.difference), (self.product, 11, 0, 11))
        self.assertEqual(self._on_hand(fba), 0)  # a sync moves no stock
        self.assertFalse(self.env["seller.os.product.map"].search([("sku", "=", "SKU-1")]))  # and maps nothing by itself
        self._stock_admin()
        row.action_set_to_amazon()
        self.assertEqual((self._on_hand(fba), row.odoo_qty, row.difference, row.is_different), (11, 11, 0, False))
        moves = self.env["stock.move"].search([("product_id", "=", self.product.id), ("is_inventory", "=", True)])
        self.assertEqual((len(moves), moves.state, moves.inventory_name), (1, "done", "Amazon's count (FBA)"))
        row.action_set_to_amazon()  # nothing to do: no second adjustment
        self.assertEqual(self.env["stock.move"].search_count([("product_id", "=", self.product.id), ("is_inventory", "=", True)]), 1)

    def test_a_sale_at_amazon_is_no_difference(self):
        """Odoo and Amazon each learn of a shipment at another moment. In between, setting the count would take it off twice."""
        fba = self._fba_warehouse()
        self._stock_admin()
        self._sync_fba(("SKU-1", 10, 0))
        self._fba().action_set_to_amazon()
        # shipped after Amazon's warehouses were read: still in that count, already out of Odoo
        self.api["orders"] = [self._fba_order("402-0000205", last_update="2026-09-25 09:00:00")]
        self._sync_fba(("SKU-1", 10, 0))
        self.assertEqual((self._on_hand(fba), self._fba().difference), (8, 0))
        self._sync_fba(("SKU-1", 8, 0), read_at="2026-09-25 10:00:00")
        self.assertEqual((self._on_hand(fba), self._fba().difference), (8, 0))
        # shipped before it, but its delivery isn't done in Odoo yet
        self.api["orders"].append(self._fba_order("402-0000206", last_update="2026-09-25 11:00:00"))
        with patch.object(SellerOsBackend, "_validate_shipped_deliveries", lambda *a: None):
            self._sync_fba(("SKU-1", 6, 0), read_at="2026-09-25 12:00:00")
        self.assertEqual((self._on_hand(fba), self._fba().difference), (8, 0))
        self._sync_fba(("SKU-1", 6, 0), read_at="2026-09-25 12:00:00")
        self.assertEqual((self._on_hand(fba), self._fba().difference), (6, 0))
        # two units got lost at Amazon: that is one
        self._sync_fba(("SKU-1", 4, 0), read_at="2026-09-25 13:00:00")
        self.assertEqual(self._fba().difference, -2)
        self.assertEqual(self.env["seller.os.fba.stock"].search([("is_different", "=", True)]), self._fba())
        self.assertNotIn(self._fba(), self.env["seller.os.fba.stock"].search([("is_different", "=", False)]))

    def test_a_sku_that_left_amazon(self):
        self._fba_warehouse()
        self._stock_admin()
        self._sync_fba(("SKU-1", 5, 0), ("NO-PRODUCT", 2, 0))
        self._fba().action_set_to_amazon()
        self.assertFalse(self._fba("NO-PRODUCT").product_id)
        self.assertEqual(self.backend.issue_count, 0)  # only an order that can't come in is an issue
        self._sync_fba(read_at="2026-09-26 08:00:00")
        self.assertFalse(self._fba("NO-PRODUCT"))
        self.assertEqual((self._fba().at_amazon, self._fba().difference), (0, -5))  # Odoo still has them
        self._fba().action_set_to_amazon()
        self._sync_fba(read_at="2026-09-27 08:00:00")
        self.assertFalse(self._fba())

    def test_a_reading_that_fails_or_never_happened_changes_nothing(self):
        self._fba_warehouse()
        self._sync_fba(("SKU-1", 5, 0))
        self._sync_fba(read_at=None)  # the service hasn't read Amazon's warehouses yet
        self.assertEqual(self._fba().at_amazon, 5)
        fake = self._fake

        def broken(backend, method, path, params=None, payload=None):
            if path.endswith("/fba-stock"):
                raise UserError("Octopus Seller error 500")
            return fake(method, path, params, payload)
        self.api["orders"] = [_order("402-0000207")]
        self.api["transactions"] = [_sale("402-0000207")]
        with patch.object(SellerOsBackend, "_api_request", broken):
            self.backend.action_sync_now()
        log = self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], order="id desc", limit=1)
        self.assertEqual((log.state, log.error_count, log.orders_created), ("partial", 1, 1))
        self.assertAlmostEqual(self._credit_on(self.backend.sales_account_id), 326.0)  # orders and settlements are in
        self.assertEqual((self._fba().at_amazon, str(self.backend.fba_read_at)), (5, "2026-09-25 08:00:00"))

    def test_two_skus_of_one_product_are_one_pile(self):
        fba = self._fba_warehouse()
        self._stock_admin()
        self._sync_fba(("SKU-1", 5, 0), ("SKU-1B", 3, 0))
        other = self._fba("SKU-1B")
        other.product_id = self.product  # chosen here, so an order of this SKU finds it too
        self.assertEqual(self.env["seller.os.product.map"].search([("sku", "=", "SKU-1B")]).product_id, self.product)
        rows = self._fba() | other
        self.assertEqual(rows.mapped("difference"), [8, 8])
        rows.action_set_to_amazon()
        self.assertEqual(self._on_hand(fba), 8)
        self._sync_fba(("SKU-1", 5, 0), ("SKU-1B", 3, 0))
        self.assertEqual((other.product_id, other.difference), (self.product, 0))

    def test_the_count_isnt_set_for_lots_or_by_anyone(self):
        fba = self._fba_warehouse()
        self.product.tracking = "lot"
        self._sync_fba(("SKU-1", 5, 0))
        manager = new_test_user(self.env, "fba_manager", groups="seller_os_connector.group_seller_os_manager",
                                company_id=self.backend.company_id.id, company_ids=[(6, 0, self.backend.company_id.ids)])
        self.assertEqual(self._fba().with_user(manager).difference, 5)  # may look
        with self.assertRaises(AccessError):
            self._fba().with_user(manager).action_set_to_amazon()
        self._stock_admin()
        answer = self._fba().action_set_to_amazon()
        self.assertIn("tracked by lots", answer["params"]["message"])
        self.assertEqual(self._on_hand(fba), 0)

    def test_the_fba_warehouse_is_another_one(self):
        fba = self._fba_warehouse()
        with self.assertRaises(ValidationError):
            self.backend.warehouse_id = fba
