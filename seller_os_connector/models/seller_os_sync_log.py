from odoo import api, fields, models


class SellerOsSyncLog(models.Model):
    _name = "seller.os.sync.log"
    _description = "Octopus Seller Sync Log"
    _order = "id desc"

    backend_id = fields.Many2one("seller.os.backend", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="backend_id.company_id", store=True, index=True)
    date_start = fields.Datetime(default=fields.Datetime.now, required=True)
    date_end = fields.Datetime()
    state = fields.Selection(
        [("running", "Running"), ("success", "Success"), ("partial", "Partial"), ("failed", "Failed"),
         ("more", "Continues")],
        default="running", required=True,
    )
    orders_created = fields.Integer()
    orders_updated = fields.Integer()
    orders_cancelled = fields.Integer()
    deliveries_validated = fields.Integer()
    invoices_created = fields.Integer()
    transactions_imported = fields.Integer()
    moves_created = fields.Integer()
    error_count = fields.Integer()
    message = fields.Text()

    def _add_error(self, text: str) -> None:
        self.error_count += 1
        self.message = ((self.message or "") + text + "\n")[-20000:]

    @api.autovacuum
    def _gc_old_logs(self) -> None:
        cutoff = fields.Datetime.subtract(fields.Datetime.now(), days=90)
        self.search([("date_start", "<", cutoff)]).unlink()
