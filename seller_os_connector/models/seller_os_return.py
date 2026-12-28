from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command

FIRST_READ_DAYS = 30  # on the first reading, what is older than this is taken as dealt with


class SellerOsReturn(models.Model):
    """Goods of an Amazon order that come back to the seller: a buyer asked to return them, or refused the parcel. The sync
    only fills these rows; Odoo's stock changes when a user says that the goods are here and fit to sell."""
    _name = "seller.os.return"
    _description = "Amazon Return"
    _check_company_auto = True
    _order = "date desc, id desc"
    _rec_name = "order_ref"

    backend_id = fields.Many2one("seller.os.backend", required=True, readonly=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    external_key = fields.Char(required=True, readonly=True)
    order_ref = fields.Char(string="Amazon Order ID", required=True, readonly=True, index=True)
    sale_order_id = fields.Many2one("sale.order", string="Sales Order", readonly=True, ondelete="set null",
                                    help="Empty: the order isn't in Odoo, for one because it is older than the first day you read from.")
    kind = fields.Selection([("return", "Returned by the buyer"), ("refused", "Refused or not delivered")], required=True, readonly=True)
    date = fields.Date(readonly=True, help="The day the buyer asked for the return, or the last news of a refused parcel.")
    sku = fields.Char(string="SKU", readonly=True)
    asin = fields.Char(string="ASIN", readonly=True)
    title = fields.Char(readonly=True)
    product_id = fields.Many2one("product.product", check_company=True, domain="[('is_storable', '=', True)]")
    quantity = fields.Integer(readonly=True)
    qty_back = fields.Integer(string="Put back", compute="_compute_qty_back", store=True, readonly=False,
                              help="Fewer than came back when some of them can't be sold again.")
    reason = fields.Char(readonly=True)
    parcel = fields.Selection([("requested", "Requested"), ("returning", "On its way"), ("arrived", "Arrived")], readonly=True,
                              help="Amazon doesn't always say that a buyer's return has arrived.")
    tracking = fields.Char(string="Return tracking", readonly=True)
    state = fields.Selection([("open", "To check"), ("stocked", "In stock"), ("closed", "Closed")], string="Status",
                             default="open", required=True, readonly=True, index=True)
    picking_id = fields.Many2one("stock.picking", string="Return transfer", readonly=True, ondelete="set null")

    _backend_key_uniq = models.Constraint("UNIQUE(backend_id, external_key)", "This return is already listed for this backend.")

    @api.depends("quantity")
    def _compute_qty_back(self) -> None:
        for rec in self:
            rec.qty_back = rec.quantity

    @api.constrains("qty_back", "quantity")
    def _check_qty_back(self) -> None:
        for rec in self:
            if not 0 < rec.qty_back <= rec.quantity:
                raise ValidationError(self.env._("Put back between 1 and %s. If none of it can be sold again, close it.", rec.quantity))

    def write(self, vals):
        res = super().write(vals)
        if vals.get("product_id"):
            self.env["seller.os.product.map"]._take_choice(self)
        return res

    @api.model
    def _take(self, backend, items: list, since) -> None:
        """Adds what is new and brings the rest up to date. A row that a user dealt with keeps its goods as they were."""
        items = {item["key"]: item for item in items}
        rows = {row.external_key: row for row in self.search([("backend_id", "=", backend.id), ("external_key", "in", list(items))])}
        orders = {order.seller_os_external_id: order.id for order in self.env["sale.order"].search([
            ("seller_os_backend_id", "=", backend.id), ("seller_os_external_id", "in", [i["order_id"] for i in items.values()])])}
        product_of = backend._products_by_sku({i["sku"] for i in items.values() if i.get("sku")})
        long_ago = fields.Date.subtract(fields.Date.today(), days=FIRST_READ_DAYS)
        new = []
        for key, item in items.items():
            product, day = product_of.get(item.get("sku")), fields.Date.to_date(item.get("date"))
            vals = {"sale_order_id": orders.get(item["order_id"], False), "parcel": item["parcel"], "tracking": item.get("tracking") or False}
            goods = {"quantity": item["qty"], "date": day, "reason": item.get("reason") or False,
                     **({"product_id": product.id} if product else {})}  # else one that a user chose stays
            row = rows.get(key)
            if not row:
                # these were dealt with before the list existed, most of them in a stock count: not one by one again
                dealt_with = not backend.returns_read_at and day and day < long_ago
                new.append({**vals, **goods, "backend_id": backend.id, "external_key": key, "order_ref": item["order_id"],
                            "kind": item["kind"], "sku": item.get("sku"), "asin": item.get("asin"), "title": item.get("title"),
                            "state": "closed" if dealt_with else "open"})
                continue
            if row.state == "open":
                vals.update(goods)
            changed = {k: v for k, v in vals.items() if (row[k].id if k.endswith("_id") else row[k]) != v}
            if changed:
                super(SellerOsReturn, row).write(changed)  # not a user's choice, so no mapping comes of it
        self.create(new)
        # refused and then delivered after all: it isn't coming back any more
        self.search([("backend_id", "=", backend.id), ("kind", "=", "refused"), ("state", "=", "open"),
                     ("external_key", "not in", list(items))] + ([("date", ">=", since)] if since else [])).unlink()

    # ------------------------------------------------------------------ buttons
    def action_close(self) -> None:
        self.filtered(lambda r: r.state == "open").state = "closed"

    def action_reopen(self) -> None:
        self.filtered(lambda r: r.state == "closed").state = "open"

    def action_put_back(self) -> dict:
        """The goods are here and can be sold again: Odoo's own return of their delivery, made by the user."""
        if not self.env.user.has_group("stock.group_stock_user"):
            raise AccessError(self.env._("Only an inventory user can change the stock."))
        done, left = 0, []
        for (_backend, ref), rows in self.filtered(lambda r: r.state == "open").grouped(lambda r: (r.backend_id, r.order_ref)).items():
            try:
                with self.env.cr.savepoint():
                    rows._put_back()
                done += len(rows)
            except UserError as e:
                left.append(f"{ref}: {e}")
        message = self.env._("Back in stock: %s.", done)
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": self.env._("Returns"), "type": "warning" if left else "success", "sticky": bool(left),
                           "message": " ".join([message] + ([self.env._("Not changed:"), "; ".join(left)] if left else [])),
                           "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    # ------------------------------------------------------------------ stock
    def _put_back(self) -> None:
        """Rows of one order: all of them come back, or none and the user reads why."""
        for row in self:
            if not row.product_id:
                raise UserError(self.env._("choose the product of SKU %s first", row.sku or "?"))
            if row.product_id.tracking in ("lot", "serial"):
                raise UserError(self.env._("%s is tracked by lots or serial numbers: return it from its delivery",
                                           row.product_id.display_name))
        backend = self.backend_id.sudo()
        if not self.sale_order_id:  # it can have come in after this return was last read
            self.sale_order_id = self.env["sale.order"].sudo().search([
                ("seller_os_backend_id", "=", backend.id), ("seller_os_external_id", "=", self[0].order_ref)], limit=1)
        transfers = self._return_deliveries() if self.sale_order_id else dict.fromkeys(self, self._receive())
        for picking in self.env["stock.picking"].with_company(self.company_id).union(transfers.values()):
            backend._validate_whole(picking)
            if picking.state != "done":  # Odoo asks something instead of doing it
                raise UserError(self.env._("Odoo couldn't finish its transfer: return it from its delivery"))
        for row, pickings in transfers.items():
            row.write({"state": "stocked", "picking_id": pickings[0].id})

    def _return_deliveries(self) -> dict:
        """Row -> the return of the delivery its goods left with, or of each when they left in parts. Never more than went out
        and isn't back yet, whether it came back through here or by hand."""
        # the button needs inventory rights only, the order is read without sales rights
        moves = self.sale_order_id.sudo().picking_ids.move_ids.filtered(
            lambda m: m.state == "done" and m.location_dest_usage == "customer")
        out = {move: move.quantity - sum(back.quantity if back.state == "done" else back.product_uom_qty
                                         for back in move.returned_move_ids if back.state != "cancel") for move in moves}
        units, deliveries_of = defaultdict(lambda: defaultdict(float)), defaultdict(list)
        for row in self:
            product, need = row.product_id, row.qty_back
            sent = moves.filtered(lambda m: m.product_id == product)
            if not sent:
                in_parts = self.sale_order_id.sudo().order_line.filtered(lambda line: line.product_id == product).move_ids & moves
                raise UserError(self.env._("%s is a kit: return its parts from the delivery", product.display_name) if in_parts else
                                self.env._("Odoo has no finished delivery of %s in this order, so it never left the stock", product.display_name))
            for move in sent:
                take = min(need, out[move])
                if take > 0:
                    units[move.picking_id.id][move.id] += take
                    out[move] -= take
                    need -= take
                    deliveries_of[row].append(move.picking_id.id)
            if need > 0:
                raise UserError(self.env._("%(product)s: %(left)s of the %(asked)s can still come back, the rest already did in Odoo",
                                           product=product.display_name, left=int(row.qty_back - need), asked=row.qty_back))
        returns = {}
        for delivery, taken in units.items():
            back = self.env["stock.picking"].with_company(self.company_id).browse(delivery)._create_return()
            for move in back.move_ids:
                # to_refund off: the order stays delivered and invoiced as it is, Amazon's settlements book the refund
                move.write({"product_uom_qty": taken.get(move.origin_returned_move_id.id, 0), "to_refund": False})
            back.move_ids.filtered(lambda m: not m.product_uom_qty).unlink()
            back.action_confirm()
            returns[delivery] = back
        return {row: self.env["stock.picking"].union(returns[d] for d in deliveries_of[row]) for row in self}

    def _receive(self):
        """The order was never in Odoo, so there is no delivery to return: its goods come in from the customer."""
        backend = self.backend_id.sudo()
        amazons = backend.with_context(active_test=False).search([]).fba_warehouse_id  # of the other stores as well
        warehouse = backend.warehouse_id or self.env["stock.warehouse"].search(
            [("company_id", "=", backend.company_id.id), ("id", "not in", amazons.ids)], limit=1)
        if not warehouse:
            raise UserError(self.env._("choose your own warehouse in the backend first"))
        receipts, customer = warehouse.in_type_id, backend.partner_id
        places = {"location_id": customer.with_company(backend.company_id).property_stock_customer.id,
                  "location_dest_id": receipts.default_location_dest_id.id}
        picking = self.env["stock.picking"].with_company(backend.company_id).create({
            **places, "picking_type_id": receipts.id, "partner_id": customer.id,
            "origin": self.env._("Return of Amazon order %s", self[0].order_ref),
            "move_ids": [Command.create({**places, "product_id": row.product_id.id, "uom_id": row.product_id.uom_id.id,
                                         "product_uom_qty": row.qty_back}) for row in self]})
        picking.action_confirm()
        return picking
