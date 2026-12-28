from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

UNITS = ("sellable", "reserved", "inbound", "damaged")


class SellerOsFbaStock(models.Model):
    """What Amazon holds of a SKU in its own warehouses, as last read, next to what Odoo has in the FBA warehouse. The sync
    only fills these rows; Odoo's stock changes when a user asks for it."""
    _name = "seller.os.fba.stock"
    _description = "Amazon FBA Stock"
    _check_company_auto = True
    _order = "sku"
    _rec_name = "sku"

    backend_id = fields.Many2one("seller.os.backend", required=True, readonly=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    fba_warehouse_id = fields.Many2one(related="backend_id.fba_warehouse_id")
    sku = fields.Char(string="SKU", required=True, readonly=True)
    asin = fields.Char(string="ASIN", readonly=True)
    title = fields.Char(readonly=True)
    product_id = fields.Many2one("product.product", check_company=True, domain="[('is_storable', '=', True)]")
    sellable = fields.Integer(readonly=True)
    reserved = fields.Integer(readonly=True, help="At Amazon for an order that hasn't shipped yet, or moving between its warehouses.")
    inbound = fields.Integer(string="On the way", readonly=True, help="In a shipment that Amazon hasn't received yet. Not counted.")
    damaged = fields.Integer(string="Unsellable", readonly=True, help="At Amazon but can't be sold. Not counted.")
    at_amazon = fields.Integer(string="At Amazon", compute="_compute_at_amazon", store=True, help="Sellable and reserved units.")
    odoo_qty = fields.Float(string="In Odoo", compute="_compute_difference", digits="Product Unit",
                            help="On hand in the FBA warehouse now.")
    difference = fields.Float(compute="_compute_difference", digits="Product Unit",
                              help="Units at Amazon that Odoo doesn't have; below zero, units Odoo has too many. An order "
                                   "that only one of the two has let go of yet doesn't count as a difference.")
    is_different = fields.Boolean(compute="_compute_difference", search="_search_is_different")

    _backend_sku_uniq = models.Constraint("UNIQUE(backend_id, sku)", "SKU already listed for this backend.")

    @api.depends("sellable", "reserved")
    def _compute_at_amazon(self) -> None:
        for rec in self:
            rec.at_amazon = rec.sellable + rec.reserved

    @api.depends("product_id", "at_amazon", "backend_id.fba_warehouse_id", "backend_id.fba_read_at")
    def _compute_difference(self) -> None:
        self.odoo_qty = self.difference = 0.0
        self.is_different = False
        for backend, rows in self.filtered("product_id.is_storable").grouped("backend_id").items():
            warehouse = backend.fba_warehouse_id
            if not warehouse:
                continue
            products = rows.product_id.sudo().with_company(backend.company_id).with_context(warehouse_id=warehouse.id)
            on_hand = {p.id: p.qty_available for p in products}
            # two SKUs can be one product: Odoo has one pile of it
            amazon = {p.id: units for p, units in self.sudo()._read_group(
                [("backend_id", "=", backend.id), ("product_id", "in", products.ids)], ["product_id"], ["at_amazon:sum"])}
            half_done = backend.sudo()._fba_half_done(products)
            for row in rows:
                pid = row.product_id.id
                row.odoo_qty = on_hand[pid]
                row.difference = amazon.get(pid, 0) + half_done[pid] - on_hand[pid]
                row.is_different = not row.product_id.uom_id.is_zero(row.difference)

    def _search_is_different(self, operator, value):
        if operator != "in":
            return NotImplemented
        rows = self.search([("product_id", "!=", False), ("backend_id.fba_warehouse_id", "!=", False)])
        return [("id", "in", rows.filtered("is_different").ids)]

    def write(self, vals):
        res = super().write(vals)
        if vals.get("product_id"):  # a product chosen here is the SKU's, for its orders too
            Map = self.env["seller.os.product.map"]
            for rec in self:
                mapping = Map.search([("backend_id", "=", rec.backend_id.id), ("sku", "=", rec.sku)], limit=1)
                if not mapping:
                    Map.create({"backend_id": rec.backend_id.id, "sku": rec.sku, "asin": rec.asin, "title": rec.title,
                                "product_id": rec.product_id.id})
                elif mapping.product_id != rec.product_id:
                    mapping.product_id = rec.product_id
        return res

    @api.model
    def _take(self, backend, items: list) -> None:
        """Amazon's new reading takes the place of the one before. A SKU that isn't in it has nothing there any more: its row
        stays with zeros while Odoo still has some of it, so that the difference shows."""
        self.invalidate_model(["odoo_qty", "difference", "is_different"])  # deliveries of this run changed them
        items = {item["sku"]: item for item in items}
        rows = {row.sku: row for row in self.search([("backend_id", "=", backend.id)])}
        product_of = {m.sku: m.product_id for m in self.env["seller.os.product.map"].search(
            [("backend_id", "=", backend.id), ("sku", "in", list(items)), ("product_id", "!=", False)])}
        by_code = defaultdict(lambda: self.env["product.product"])
        for product in self.env["product.product"].search([("default_code", "in", list(items.keys() - product_of.keys())),
                                                           ("company_id", "in", [backend.company_id.id, False])]):
            by_code[product.default_code] |= product
        product_of.update({code: product for code, product in by_code.items() if len(product) == 1})
        new = []
        for sku, item in items.items():
            product = product_of.get(sku)
            vals = {"asin": item.get("asin") or False, "title": item.get("title") or False,
                    "product_id": product.id if product else False, **{k: int(item.get(k) or 0) for k in UNITS}}
            row = rows.get(sku)
            if not row:
                new.append({**vals, "backend_id": backend.id, "sku": sku})
                continue
            changed = {k: v for k, v in vals.items() if (row.product_id.id if k == "product_id" else row[k]) != v}
            if changed:
                super(SellerOsFbaStock, row).write(changed)  # not a user's choice, so no mapping comes of it
        self.create(new)
        gone = self.browse([row.id for sku, row in rows.items() if sku not in items])
        gone.filtered(lambda r: any(r[k] for k in UNITS)).write(dict.fromkeys(UNITS, 0))
        gone.filtered(lambda r: not r.odoo_qty).unlink()

    def action_set_to_amazon(self) -> dict:
        """Odoo's stock in the FBA warehouse becomes Amazon's count, as an inventory adjustment of the user's own."""
        if not self.env.user.has_group("stock.group_stock_manager"):
            raise AccessError(self.env._("Only an inventory administrator can change the stock."))
        rows, done, left = self.filtered("is_different"), 0, []
        for (backend, product), same in rows.grouped(lambda r: (r.backend_id, r.product_id)).items():
            if product.tracking != "none":
                left.append(self.env._("%s: it is tracked by lots or serial numbers", product.display_name))
                continue
            location = backend.fba_warehouse_id.lot_stock_id
            Quant = self.env["stock.quant"].with_company(backend.company_id).with_context(
                inventory_mode=True, inventory_name=self.env._("Amazon's count (FBA)"))
            count = Quant._gather(product, location, strict=True)[:1].quantity + same[0].difference
            if product.uom_id.compare(count, 0) < 0:
                left.append(self.env._("%s: its stock is in another location of the warehouse", product.display_name))
                continue
            try:
                with self.env.cr.savepoint():
                    quant = Quant.create({"product_id": product.id, "location_id": location.id, "inventory_quantity": count})
                    if isinstance(quant.action_apply_inventory(), dict):  # Odoo asks something instead of doing it
                        raise UserError(self.env._("its count is open in Physical Inventory"))
                done += 1
            except UserError as e:  # a kit, for one: Odoo counts its components
                left.append(f"{product.display_name}: {e}")
        self.invalidate_recordset(["odoo_qty", "difference", "is_different"])
        message = self.env._("Stock set to Amazon's count for %s product(s).", done)
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": self.env._("FBA Stock"), "type": "warning" if left else "success", "sticky": bool(left),
                           "message": " ".join([message] + ([self.env._("Not changed:"), "; ".join(left)] if left else [])),
                           "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}
