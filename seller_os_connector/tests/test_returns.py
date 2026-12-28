from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged

from odoo.addons.seller_os_connector.models.seller_os_backend import SellerOsBackend
from .common import SellerOsCommon, _order


def _back(oid, item="i1", kind="return", **kw):
    """A row of /api/v1/returns. The service's own tests check that a real one has these fields."""
    row = {"key": f"{oid}/{item}", "order_id": oid, "kind": kind, "sku": "SKU-1", "asin": "B01", "title": "Widget", "qty": 1,
           "date": str(fields.Date.subtract(fields.Date.today(), days=1)), "reason": "Defective", "parcel": "requested",
           "tracking": None}
    return {**row, **kw}


@tagged("post_install", "-at_install")
class TestSellerOsReturns(SellerOsCommon):

    def setUp(self):
        super().setUp()
        self.backend.auto_validate_delivery = True
        self.backend.sudo().returns_read_at = "2026-09-25 08:00:00"  # not the first reading: it has rules of its own
        self.env.user.write({"group_ids": [(4, self.env.ref("stock.group_stock_user").id)]})
        self.warehouse = self.env["stock.warehouse"].search([("company_id", "=", self.backend.company_id.id)], limit=1)

    def _returns(self):
        return self.env["seller.os.return"].search([("backend_id", "=", self.backend.id)], order="external_key")

    def _sent(self, oid, **kw):
        """An order whose goods have left Odoo's stock (two widgets, unless it says otherwise)."""
        self.api["orders"] = [_order(oid, **kw)]
        self._sync()
        return self._orders().filtered(lambda o: o.client_order_ref == oid)

    def _user(self, login, groups):
        company = self.backend.company_id
        return new_test_user(self.env, login, groups=f"seller_os_connector.group_seller_os_manager{groups}",
                             company_id=company.id, company_ids=[(6, 0, company.ids)])

    def test_goods_are_back_in_stock_with_one_click(self):
        """By someone with inventory rights and no others. They come in at the cost they left with, and the order stays
        delivered and invoiced as it was: Amazon's settlements book the refund."""
        self.product.categ_id = self.env["product.category"].sudo().create({"name": "Average cost", "property_cost_method": "average"})
        today = fields.Datetime.now()
        self.product.standard_price = 40
        with freeze_time(today + timedelta(days=1)):
            order = self._sent("402-0000301")
        delivery = order.picking_ids
        with freeze_time(today + timedelta(days=2)):
            self.product.standard_price = 55
        self.api["returns"] = [_back("402-0000301", qty=2)]
        log, row = self._sync(), self._returns()
        self.assertEqual((log.state, row.state, row.sale_order_id, row.product_id, row.qty_back),
                         ("success", "open", order, self.product, 2))
        self.assertEqual((self._on_hand(self.warehouse), self.backend.returns_count), (-2, 1))  # a sync moves no stock
        before = (order.order_line.mapped("qty_delivered"), order.invoice_status)
        with freeze_time(today + timedelta(days=3)):
            answer = row.with_user(self._user("keeper", ",stock.group_stock_user")).action_put_back()
        self.assertEqual(answer["params"]["type"], "success")
        self.env.invalidate_all()
        self.assertEqual((row.state, row.picking_id.state, row.picking_id.return_id), ("stocked", "done", delivery))
        self.assertEqual((self._on_hand(self.warehouse), self.backend.returns_count), (0, 0))
        self.assertEqual((order.order_line.mapped("qty_delivered"), order.invoice_status), before)
        self.assertAlmostEqual(delivery.move_ids.value, -80)  # what leaves the stock is a minus in Odoo 20
        self.assertAlmostEqual(row.picking_id.move_ids.value, 80)
        row.action_put_back()  # it is dealt with
        self.assertEqual((self._on_hand(self.warehouse), len(order.picking_ids)), (0, 2))

    def test_only_what_can_be_sold_again(self):
        self._sent("402-0000302")
        self.api["returns"] = [_back("402-0000302", qty=2)]
        self._sync()
        row = self._returns()
        for wrong in (0, 3):
            with self.assertRaises(ValidationError):
                row.qty_back = wrong
        row.qty_back = 1
        row.action_put_back()
        self.assertEqual((row.state, self._on_hand(self.warehouse)), ("stocked", -1))

    def test_never_more_than_went_out(self):
        """A return that somebody makes on the delivery by hand counts as well, finished or not."""
        order = self._sent("402-0000303")
        by_hand = order.picking_ids._create_return()
        by_hand.move_ids.product_uom_qty = 1
        self.api["returns"] = [_back("402-0000303", qty=2)]
        self._sync()
        row = self._returns()
        answer = row.action_put_back()
        self.assertIn("1 of the 2", answer["params"]["message"])
        self.assertEqual((row.state, len(order.picking_ids), self._on_hand(self.warehouse)), ("open", 2, -2))
        row.qty_back = 1
        row.action_put_back()
        self.assertEqual((row.state, self._on_hand(self.warehouse)), ("stocked", -1))
        self.api["returns"].append(_back("402-0000303", "i2"))
        self._sync()
        again = self._returns() - row
        self.assertIn("0 of the 1", again.action_put_back()["params"]["message"])
        self.assertEqual((again.state, by_hand.state != "done", self._on_hand(self.warehouse)), ("open", True, -1))

    def test_a_refused_parcel_comes_back_as_one(self):
        gadget = self.env["product.product"].create({"name": "Gadget", "default_code": "SKU-2", "type": "consu", "is_storable": True})
        order = self._sent("402-0000304", lines=[{"sku": "SKU-1", "title": "Widget", "qty": 2, "price": 200.0},
                                                 {"sku": "SKU-2", "title": "Gadget", "qty": 1, "price": 126.0}])
        refused = {"kind": "refused", "parcel": "arrived", "reason": "Refused or not delivered"}
        self.api["returns"] = [_back("402-0000304", "SKU-1", qty=2, **refused), _back("402-0000304", "SKU-2", sku="SKU-2", **refused)]
        self._sync()
        rows = self._returns()
        rows.action_put_back()
        self.assertEqual((rows.mapped("state"), len(rows.picking_id), len(order.picking_ids)), (["stocked", "stocked"], 1, 2))
        self.assertEqual({m.product_id: m.quantity for m in rows.picking_id.move_ids}, {self.product: 2, gadget: 1})
        self.assertEqual((self._on_hand(self.warehouse), gadget.qty_available), (0, 0))

    def test_goods_that_left_in_two_deliveries(self):
        """Each part comes back on its own delivery, and all of them arrive."""
        order = self._sent("402-0000305", status="Unshipped")
        for _half in range(2):
            delivery = order.picking_ids.filtered(lambda p: p.state != "done")
            delivery.move_ids.write({"quantity": 1, "picked": True})
            delivery.with_context(skip_backorder=True, skip_sms=True).button_validate()
        self.assertEqual((order.picking_ids.mapped("state"), self._on_hand(self.warehouse)), (["done", "done"], -2))
        before = (order.order_line.mapped("qty_delivered"), order.invoice_status)
        self.api["returns"] = [_back("402-0000305", qty=2)]
        self._sync()
        row = self._returns()
        row.action_put_back()
        self.assertEqual((row.state, order.picking_ids.mapped("state"), self._on_hand(self.warehouse)), ("stocked", ["done"] * 4, 0))
        self.assertEqual((order.order_line.mapped("qty_delivered"), order.invoice_status), before)
        row.action_put_back()  # it is dealt with
        self.assertEqual((len(order.picking_ids), self._on_hand(self.warehouse)), (4, 0))

    def test_what_never_left_the_stock_cant_come_back(self):
        """One order that can't be put back doesn't hold up the others, and says why."""
        self._sent("402-0000306")
        self.backend.auto_validate_delivery = False
        waiting = self._sent("402-0000307")
        self.api["returns"] = [_back("402-0000306"), _back("402-0000307")]
        self._sync()
        rows = self._returns()
        answer = rows.action_put_back()["params"]
        self.assertEqual((answer["type"], rows.mapped("state")), ("warning", ["stocked", "open"]))
        self.assertIn("Back in stock: 1.", answer["message"])
        self.assertIn("402-0000307: Odoo has no finished delivery", answer["message"])
        self.assertEqual((len(waiting.picking_ids), self._on_hand(self.warehouse)), (1, -1))

    def test_an_order_from_before_odoo(self):
        """Without a delivery to return, its goods come in from the customer: into the seller's own warehouse, once."""
        fba, second = self.env["stock.warehouse"].sudo().create([
            {"name": f"Amazon {code}", "code": code, "company_id": self.backend.company_id.id, "sequence": -5}
            for code in ("FBA", "FBA2")]).sudo(False)
        self.backend.fba_warehouse_id = fba
        self.backend.sudo().copy({"name": "Second", "api_key": "sos_two", "fba_warehouse_id": second.id})
        self.product.standard_price = 40
        self.api["returns"] = [_back("402-0000001", qty=2)]
        self._sync()
        row = self._returns()
        self.assertFalse(row.sale_order_id)
        row.with_user(self._user("keeper2", ",stock.group_stock_user")).action_put_back()
        self.env.invalidate_all()
        move = row.picking_id.move_ids
        self.assertEqual((row.state, row.picking_id.state, move.location_id.usage), ("stocked", "done", "customer"))
        self.assertEqual((self._on_hand(self.warehouse), self._on_hand(fba), self._on_hand(second)), (2, 0, 0))
        self.assertIn("402-0000001", row.picking_id.origin)
        self.assertAlmostEqual(move.value, 80)
        row.action_put_back()
        self.assertEqual(self._on_hand(self.warehouse), 2)

    def test_amazons_warehouse_is_no_place_for_it(self):
        self.backend.fba_warehouse_id = self.warehouse  # and the company has no other one
        self.api["returns"] = [_back("402-0000001")]
        self._sync()
        row = self._returns()
        self.assertIn("choose your own warehouse", row.action_put_back()["params"]["message"])
        self.assertEqual((row.state, row.picking_id.id, self._on_hand(self.warehouse)), ("open", False, 0))

    def test_nothing_stays_half_done(self):
        """When Odoo doesn't finish a transfer, its order is as it was before, and the others are back."""
        stuck, fine = self._sent("402-0000316"), self._sent("402-0000317")
        delivery, validate = stuck.picking_ids, SellerOsBackend._validate_whole
        self.api["returns"] = [_back("402-0000316"), _back("402-0000317")]
        self._sync()
        rows = self._returns()

        def asks_first(backend, picking):
            if picking.return_id != delivery:
                validate(backend, picking)
        with patch.object(SellerOsBackend, "_validate_whole", asks_first):
            answer = rows.action_put_back()["params"]
        self.assertIn("402-0000316: Odoo couldn't finish its transfer", answer["message"])
        self.assertEqual((rows.mapped("state"), stuck.picking_ids, len(fine.picking_ids)), (["open", "stocked"], delivery, 2))
        self.assertEqual(self._on_hand(self.warehouse), -3)
        rows.action_put_back()  # the next time it goes well
        self.assertEqual((rows.mapped("state"), self._on_hand(self.warehouse)), (["stocked", "stocked"], -2))

    def test_an_order_that_comes_in_after_its_return(self):
        self.api["returns"] = [_back("402-0000308"), _back("402-0000309")]
        self._sync()
        self.api["returns"] = [_back("402-0000309")]  # the other one isn't read again any more
        first, second = self._sent("402-0000308"), self._sent("402-0000309")
        old, linked = self._returns()
        self.assertEqual((old.sale_order_id.id, linked.sale_order_id), (False, second))
        old.action_put_back()
        self.assertEqual((old.sale_order_id, old.picking_id.return_id), (first, first.picking_ids - old.picking_id))

    def test_lots_and_kits_go_back_on_their_delivery(self):
        order = self._sent("402-0000310")
        self.api["returns"] = [_back("402-0000310")]
        self._sync()
        row = self._returns()
        # a kit's delivery holds its parts, for the same order line
        part = self.env["product.product"].create({"name": "Part", "type": "consu", "is_storable": True})
        delivery = order.picking_ids
        kit = self.env["product.product"].create({"name": "Kit", "default_code": "KIT", "type": "consu", "is_storable": True})
        line = order.order_line.filtered(lambda l: l.product_id == self.product)
        self.env.flush_all()
        self.env.cr.execute("UPDATE stock_move SET product_id = %s WHERE id = %s", (part.id, delivery.move_ids.id))
        self.env.cr.execute("UPDATE sale_order_line SET product_id = %s WHERE id = %s", (kit.id, line.id))
        self.env.invalidate_all()
        row.product_id = kit
        self.assertIn("is a kit", row.action_put_back()["params"]["message"])
        kit.tracking = "lot"
        self.assertIn("tracked by lots", row.action_put_back()["params"]["message"])
        self.assertEqual((row.state, order.picking_ids), ("open", delivery))

    def test_the_first_reading_takes_old_ones_as_dealt_with(self):
        self.backend.sudo().returns_read_at = False
        self.backend.import_orders_since = "2026-06-01"
        self.api["returns"] = [_back("402-0000001", date="2026-08-20"), _back("402-0000002", date="2026-09-24"),
                               _back("402-0000003", date=None)]
        with freeze_time("2026-09-25 12:00:00"):
            self._sync()
        self.assertEqual(self.asked["returns"], {"currency": "EGP", "since": "2026-06-01"})
        self.assertEqual(self._returns().mapped("state"), ["closed", "open", "open"])
        # from then on the last weeks are read again, and one that Amazon tells of late is still to check
        self.api["returns"].append(_back("402-0000004", date="2026-08-21"))
        with freeze_time("2026-09-25 12:15:00"):
            self._sync()
        self.assertEqual(self.asked["returns"]["since"], "2026-07-27")
        self.assertEqual(self._returns().mapped("state"), ["closed", "open", "open", "open"])
        self.backend.import_orders_since = "2026-05-01"  # an earlier first day: from there again
        with freeze_time("2026-09-25 12:30:00"):
            self._sync()
        self.assertEqual(self.asked["returns"]["since"], "2026-05-01")
        self._returns()[0].action_reopen()
        self.assertEqual(self._returns().mapped("state"), ["open"] * 4)

    def test_news_from_amazon_leave_what_a_user_did(self):
        self.api["returns"] = [_back("402-0000311", "a"), _back("402-0000311", "b"),
                               _back("402-0000312", "SKU-1", "refused", parcel="returning")]
        self._sync()
        closed, waiting, refused = self._returns()
        closed.action_close()
        news = {"qty": 2, "parcel": "arrived", "tracking": "T1", "reason": "Not as described"}
        self.api["returns"] = [{**row, **news} for row in self.api["returns"][:2]]
        self._sync()
        self.assertEqual((closed.state, closed.quantity, closed.reason, closed.parcel, closed.tracking),
                         ("closed", 1, "Defective", "arrived", "T1"))
        self.assertEqual((waiting.state, waiting.quantity, waiting.qty_back, waiting.reason, waiting.parcel),
                         ("open", 2, 2, "Not as described", "arrived"))
        self.assertFalse(refused.exists())  # the parcel was delivered after all
        self.api["returns"] = []
        self._sync()
        self.assertEqual(self._returns(), closed | waiting)  # a buyer's return is only out of the weeks that are read

    def test_the_product_of_a_sku_odoo_doesnt_know(self):
        self.api["returns"] = [_back("402-0000313", sku="OLD-SKU")]
        self._sync()
        row = self._returns()
        self.assertEqual((row.product_id.id, self.backend.issue_count), (False, 0))
        self.assertIn("choose the product of SKU OLD-SKU", row.action_put_back()["params"]["message"])
        row.product_id = self.product  # for the orders of this SKU too
        self.assertEqual(self.env["seller.os.product.map"].search([("sku", "=", "OLD-SKU")]).product_id, self.product)
        self._sync()
        self.assertEqual(row.product_id, self.product)

    def test_a_product_chosen_for_a_row_without_a_sku_stays(self):
        self.api["returns"] = [_back("402-0000318", sku=None)]
        self._sync()
        row = self._returns()
        self.assertFalse(row.product_id)
        row.product_id = self.product
        self.api["returns"][0]["parcel"] = "arrived"
        self._sync()
        self.assertEqual((row.parcel, row.product_id), ("arrived", self.product))

    def test_who_may_change_the_stock(self):
        self._sent("402-0000314")
        self.api["returns"] = [_back("402-0000314")]
        self._sync()
        row = self._returns().with_user(self._user("no_stock", ""))
        with self.assertRaises(AccessError):
            row.action_put_back()
        row.action_close()
        self._returns().action_put_back()  # closed means that the stock stays as it is
        self.assertEqual((self._returns().state, self._on_hand(self.warehouse)), ("closed", -2))

    def test_a_reading_that_fails_leaves_the_rest(self):
        """Neither of the two lists holds up the orders, or the other one."""
        def sync_without(failing):
            def answer(backend, method, path, params=None, payload=None):
                if path.endswith(failing):
                    raise UserError("Octopus Seller error 500")
                return self._fake(method, path, params, payload)
            self.asked.clear()
            with patch.object(SellerOsBackend, "_api_request", answer):
                self.backend.action_sync_now()
            log = self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], order="id desc", limit=1)
            return log.state, log.error_count, log.orders_created, len(self._returns())
        self.api.update({"orders": [_order("402-0000315")], "returns": [_back("402-0000315")]})
        self.assertEqual(sync_without("/returns"), ("partial", 1, 1, 0))
        self.assertIn("fba-stock", self.asked)
        self.assertEqual(str(self.backend.returns_read_at), "2026-09-25 08:00:00")  # so the next one reads the same days
        self.assertEqual(sync_without("/fba-stock"), ("partial", 1, 0, 1))
        self.assertGreater(str(self.backend.returns_read_at), "2026-09-25 08:00:00")
