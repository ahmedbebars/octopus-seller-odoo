from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon

from odoo.addons.seller_os_connector.models.seller_os_backend import SellerOsBackend


def _order(oid, status="Shipped", lines=None, total=326.0):
    return {"amazon_order_id": oid, "status": status, "purchase_date": "2026-09-20 10:00:00",
            "last_update": "2026-09-21 10:00:00", "total": total, "currency": "EGP",
            "lines": lines if lines is not None else [{"sku": "SKU-1", "asin": "B01", "title": "Widget", "qty": 2, "price": 300.0}]}


def _sale(oid, amount=326.0, day="2026-09-20"):
    return {"external_id": f"{oid}:sale", "kind": "sale", "amount": amount, "date": day, "order_id": oid}


class SellerOsCommon(AccountTestInvoicingCommon):
    """An Egyptian company with one product, connected to a service whose answers each test writes itself."""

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
        self.asked = {}  # and what it was asked last, per answer

    def _fake(self, method, path, params=None, payload=None):
        key = path.rstrip("/").split("/")[-1]
        self.asked[key] = params or {}
        since = (params or {}).get("posted_after", "")[:10]  # settlements are asked for by Amazon's date
        return {"items": [x for x in self.api.get(key, []) if key != "transactions" or x["date"] >= since], "next_cursor": None}

    def _sync(self):
        with patch.object(SellerOsBackend, "_api_request", lambda s, *a, **k: self._fake(*a, **k)):
            self.backend.action_sync_now()
        # the log is created in a sudo env, so read it fresh instead of through the cached one2many
        return self.env["seller.os.sync.log"].search([("backend_id", "=", self.backend.id)], order="id desc", limit=1)

    def _orders(self):
        return self.env["sale.order"].search([("seller_os_backend_id", "=", self.backend.id)])

    def _on_hand(self, warehouse):
        return self.product.with_context(warehouse_id=warehouse.id).qty_available
