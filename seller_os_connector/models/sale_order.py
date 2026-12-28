from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    seller_os_backend_id = fields.Many2one("seller.os.backend", index=True, copy=False, readonly=True, ondelete="restrict")
    seller_os_external_id = fields.Char(string="Amazon Order ID", index=True, copy=False, readonly=True)
    seller_os_status = fields.Char(string="Amazon Status", copy=False, readonly=True)
    seller_os_fba = fields.Boolean(string="Shipped by Amazon", copy=False, readonly=True,
                                   help="Amazon packs and ships this order from its own warehouse (FBA).")
    seller_os_shipped_at = fields.Datetime(string="Shipped at", copy=False, readonly=True)

    _seller_os_uniq = models.Constraint(
        "UNIQUE(seller_os_backend_id, seller_os_external_id)",
        "This Amazon order was already imported for this backend.",
    )
