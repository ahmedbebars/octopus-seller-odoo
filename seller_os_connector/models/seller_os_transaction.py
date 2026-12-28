from odoo import fields, models


class SellerOsTransaction(models.Model):
    """Staging of settled Amazon money movements. Unique external_id makes imports idempotent;
    move_id links each row to the (single) journal entry that booked it."""
    _name = "seller.os.transaction"
    _description = "Octopus Seller Settled Transaction"
    _check_company_auto = True
    _order = "date desc, id desc"

    backend_id = fields.Many2one("seller.os.backend", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    currency_id = fields.Many2one(related="company_id.currency_id")
    external_id = fields.Char(required=True, index=True)
    date = fields.Date(required=True, index=True)
    kind = fields.Selection([("sale", "Sale"), ("fee", "Amazon Fee"), ("refund", "Refund"),
                             ("account_fee", "Account-level Fee")], required=True)
    amount = fields.Monetary(currency_field="currency_id")  # signed: sale +, fee/refund -
    order_ref = fields.Char(string="Amazon order", index=True)
    sku = fields.Char(string="SKU")
    on_invoice = fields.Boolean(string="Paid an invoice", readonly=True)  # booked on the customer's balance, not as a sale
    move_id = fields.Many2one("account.move", string="Journal Entry", copy=False, index=True, check_company=True, readonly=True)

    _backend_ext_uniq = models.Constraint("UNIQUE(backend_id, external_id)", "Transaction already imported.")
