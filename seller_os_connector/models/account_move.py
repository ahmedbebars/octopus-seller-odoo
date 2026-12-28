from odoo import fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    seller_os_backend_id = fields.Many2one("seller.os.backend", index=True, copy=False, readonly=True, ondelete="restrict")
    seller_os_key = fields.Char(index=True, copy=False, readonly=True)  # "<date>#<n>"

    _seller_os_key_uniq = models.Constraint(
        "UNIQUE(seller_os_backend_id, seller_os_key)", "Octopus Seller journal entry already exists.")
