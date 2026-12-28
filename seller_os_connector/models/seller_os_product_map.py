from odoo import api, fields, models


class SellerOsProductMap(models.Model):
    """SKU -> product link. Rows in state 'unmatched' are the mapping issues a user must resolve."""
    _name = "seller.os.product.map"
    _description = "Octopus Seller SKU Mapping"
    _check_company_auto = True
    _order = "state desc, sku"

    backend_id = fields.Many2one("seller.os.backend", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    sku = fields.Char(string="SKU", required=True, index=True)
    asin = fields.Char(string="ASIN")
    title = fields.Char()
    last_price = fields.Float()
    product_id = fields.Many2one("product.product", check_company=True)
    state = fields.Selection([("unmatched", "Unmatched"), ("matched", "Matched")],
                             compute="_compute_state", store=True, index=True)

    _backend_sku_uniq = models.Constraint("UNIQUE(backend_id, sku)", "SKU already mapped for this backend.")

    def write(self, vals):
        newly = self.filtered(lambda m: not m.product_id) if vals.get("product_id") else self.browse()
        res = super().write(vals)
        newly.backend_id._read_waiting_orders_again()
        return res

    @api.depends("product_id")
    def _compute_state(self) -> None:
        for rec in self:
            rec.state = "matched" if rec.product_id else "unmatched"
