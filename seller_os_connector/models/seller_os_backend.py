import ipaddress
import logging
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import psycopg2
import pytz
import requests

from odoo import api, fields, models, modules
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.fields import Command
from odoo.tools import SQL

_logger = logging.getLogger(__name__)
SERVICE_URL = "https://seller.octopus-networks.com"
# the sync posts into these as superuser, so only accounting administrators may point it elsewhere
ACCOUNTING_FIELDS = ("journal_id", "invoice_journal_id", "clearing_account_id", "sales_account_id",
                     "fee_account_id", "refund_account_id")
# a run stops by itself after this long and the next one goes on: Odoo ends requests and jobs at 120 seconds
RUN_SECONDS = 45
CHUNK = 25  # records between two saves
DAY_CLOSED = timedelta(hours=6)  # a day is booked this long after it ended: by then all its settlements are here
RETURNS_AGAIN = timedelta(days=60)  # how far back a return is read again: its parcel is on the way for weeks
MARKET_TZ = {"EGP": "Africa/Cairo", "SAR": "Asia/Riyadh", "AED": "Asia/Dubai"}  # the day an order counts in


class SyncPaused(Exception):
    """This run stops here; what it did is saved and the next run goes on from there."""


class UnmappedSkuError(UserError):
    """Raised inside the per-order savepoint; the lines are re-recorded as mapping issues after rollback."""

    def __init__(self, message, lines):
        super().__init__(message)
        self.lines = lines


TIMEOUT = (5, 30)  # connect, read (seconds)


def _is_private_host(host: str) -> bool:
    """Plain http is allowed only inside private networks (LAN, Tailscale 100.64/10, docker service names)."""
    if host in ("localhost",) or "." not in host:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")


class SellerOsBackend(models.Model):
    _name = "seller.os.backend"
    _description = "Octopus Seller Backend"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _check_company_auto = True

    name = fields.Char(required=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    base_url = fields.Char(string="Octopus Seller URL", required=True, tracking=True,
                           default=SERVICE_URL, help="https://seller.octopus-networks.com (shown in Octopus Seller under Settings, Odoo), or http://api:8000 on the same private network")
    api_key = fields.Char(string="API Key", groups="base.group_system", copy=False)
    company_id = fields.Many2one("res.company", required=True, index=True, default=lambda self: self.env.company)
    currency_id = fields.Many2one(related="company_id.currency_id")

    # sales
    partner_id = fields.Many2one("res.partner", string="Generic Customer", check_company=True,
                                 help="Amazon does not share buyer details; all orders use this customer.")
    team_id = fields.Many2one("crm.team", check_company=True)
    warehouse_id = fields.Many2one("stock.warehouse", check_company=True)
    fba_warehouse_id = fields.Many2one(
        "stock.warehouse", string="Amazon (FBA) warehouse", check_company=True, domain="[('id', '!=', warehouse_id)]",
        help="A warehouse of its own for the goods Amazon keeps. New orders that Amazon ships itself leave from it, not from "
             "your warehouse, and their deliveries are validated when Amazon reports them shipped. Goods you send to Amazon: "
             "record them as a transfer to this warehouse. Empty: every order leaves from your warehouse.")
    shipping_product_id = fields.Many2one("product.product", check_company=True, domain="[('type', '=', 'service')]",
                                          help="A service product for what the buyer paid beyond the items: shipping, or a "
                                               "discount when it is less. It keeps the order's total equal to Amazon's.")
    tax_ids = fields.Many2many("account.tax", string="Taxes on lines", check_company=True,
                               domain="[('type_tax_use', '=', 'sale')]",
                               help="Amazon.eg prices include VAT: use a tax-included tax, or leave empty.")
    auto_confirm_shipped = fields.Boolean(default=True)
    auto_validate_delivery = fields.Boolean(
        help="Validate the delivery when Amazon reports the order Shipped (seller ships it). "
             "Stock goes negative until real on-hand quantities are recorded.")
    auto_invoice = fields.Boolean(
        help="Create and post a customer invoice for every shipped Amazon order (needed for ETA e-receipts). "
             "Products invoiced on delivered quantities wait for their delivery. "
             "The settlement of an invoiced order pays its invoice. An order whose settlement was already booked "
             "as a sale is not invoiced, so no revenue is counted twice.")
    invoice_journal_id = fields.Many2one("account.journal", check_company=True, domain="[('type', '=', 'sale')]")
    invoice_orders_since = fields.Date(
        help="Only invoice orders bought from this date. Leave it empty to invoice every shipped order.")
    auto_create_product = fields.Boolean(help="Create a goods product for unknown SKUs instead of reporting a mapping issue.")
    import_orders_since = fields.Date(
        default=fields.Date.context_today,
        help="Orders bought and settlements posted before this day are left out. Choose an earlier day to bring older "
             "ones in: their deliveries and entries are created too. Empty: everything Octopus Seller has.")

    # accounting
    book_finance = fields.Boolean(string="Book settlements", default=True,
                                  help="One balanced entry for each day, made the next morning when the day is complete. "
                                       "A settlement that Amazon reports later gets an entry of its own.")
    journal_id = fields.Many2one("account.journal", check_company=True, domain="[('type', '=', 'general')]")
    clearing_account_id = fields.Many2one("account.account", string="Amazon clearing account", check_company=True,
                                          help="What Amazon owes you; reconcile it with the payouts on your bank.")
    sales_account_id = fields.Many2one("account.account", string="Sales account", check_company=True)
    fee_account_id = fields.Many2one("account.account", string="Amazon fees account", check_company=True)
    refund_account_id = fields.Many2one("account.account", string="Refunds account", check_company=True)

    # state
    last_order_sync = fields.Datetime(copy=False, readonly=True)
    last_finance_sync = fields.Datetime(copy=False, readonly=True)
    fba_read_at = fields.Datetime(string="FBA stock read at", copy=False, readonly=True,
                                  help="When Octopus Seller last read Amazon's own warehouses.")
    fba_count = fields.Integer(compute="_compute_counts")
    returns_read_at = fields.Datetime(copy=False, readonly=True)
    returns_count = fields.Integer(compute="_compute_counts")
    orders_waiting_from = fields.Datetime(copy=False, readonly=True,
                                          help="Oldest order left out because one of its SKUs has no product. Once a SKU is "
                                               "mapped, the next sync reads again from here.")
    # where the next run goes on when one stopped halfway, and what this pass has to read again
    last_run = fields.Datetime(copy=False, readonly=True)
    orders_cursor = fields.Char(copy=False, readonly=True)
    orders_run_start = fields.Datetime(copy=False, readonly=True)
    orders_retry_from = fields.Datetime(copy=False, readonly=True)
    finance_cursor = fields.Char(copy=False, readonly=True)
    finance_run_start = fields.Datetime(copy=False, readonly=True)
    log_ids = fields.One2many("seller.os.sync.log", "backend_id")
    log_count = fields.Integer(compute="_compute_counts")
    issue_count = fields.Integer(compute="_compute_counts")

    _name_company_uniq = models.Constraint("UNIQUE(name, company_id)", "Backend name must be unique per company.")
    _fba_warehouse_uniq = models.Constraint("UNIQUE(fba_warehouse_id)", "This warehouse already holds the FBA stock of another backend.")

    @api.constrains("warehouse_id", "fba_warehouse_id")
    def _check_fba_warehouse(self) -> None:
        for rec in self:
            if rec.fba_warehouse_id and rec.fba_warehouse_id == rec.warehouse_id:
                raise ValidationError(self.env._("Amazon's warehouse has to be another one than yours."))

    @api.constrains("base_url")
    def _check_base_url(self) -> None:
        for rec in self:
            url = urlparse(rec.base_url or "")
            if url.scheme == "https" or (url.scheme == "http" and _is_private_host(url.hostname or "")):
                continue
            raise ValidationError(self.env._("Use https:// (plain http is only allowed on a private network)."))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        # the records, not the values: a default can come through the context, and a form sends its empty fields too
        self._check_guarded(any(rec.base_url != SERVICE_URL for rec in records),
                            any(rec[name] for rec in records for name in ACCOUNTING_FIELDS))
        return records

    def _check_guarded(self, address: bool, accounts: bool) -> None:
        if address and not self.env.is_system():
            raise AccessError(self.env._("Only an administrator can set the Octopus Seller URL (the API key is sent there)."))
        if accounts and not self.env.su and not self.env.user.has_group("account.group_account_manager"):
            raise AccessError(self.env._("Only an accounting administrator can change the journals and accounts "
                                         "Octopus Seller posts to."))

    def write(self, vals):
        # the admin-only API key is sent to base_url: a manager repointing it would receive the key
        self._check_guarded("base_url" in vals and any(rec.base_url != vals["base_url"] for rec in self),
                            any(name in vals for name in ACCOUNTING_FIELDS))
        moved = self.browse()
        if "import_orders_since" in vals:
            day = fields.Date.to_date(vals["import_orders_since"])
            moved = self.filtered(lambda b: b.import_orders_since != day)
        res = super().write(vals)
        if "base_url" in vals or "api_key" in vals:  # another account: its pages are others
            super().write({"orders_cursor": False, "finance_cursor": False})
        if moved:  # read from the new day; what is already here isn't imported twice
            super(SellerOsBackend, moved).write({"last_order_sync": False, "last_finance_sync": False, "returns_read_at": False,
                                                 "orders_cursor": False, "finance_cursor": False})
        return res

    @api.ondelete(at_uninstall=False)
    def _unlink_except_used(self) -> None:
        for model in ("sale.order", "account.move"):
            if self.env[model].sudo().search_count([("seller_os_backend_id", "in", self.ids)], limit=1):
                raise UserError(self.env._("Orders or entries came in through this backend. Archive it instead: a new "
                                           "one would bring all of them in a second time."))

    def _compute_counts(self) -> None:
        logs = dict(self.env["seller.os.sync.log"]._read_group([("backend_id", "in", self.ids)], ["backend_id"], ["__count"]))
        issues = dict(self.env["seller.os.product.map"]._read_group(
            [("backend_id", "in", self.ids), ("state", "=", "unmatched")], ["backend_id"], ["__count"]))
        fba = dict(self.env["seller.os.fba.stock"]._read_group([("backend_id", "in", self.ids)], ["backend_id"], ["__count"]))
        returns = dict(self.env["seller.os.return"]._read_group(
            [("backend_id", "in", self.ids), ("state", "=", "open")], ["backend_id"], ["__count"]))
        for rec in self:
            rec.fba_count = fba.get(rec, 0)
            rec.returns_count = returns.get(rec, 0)
            rec.log_count = logs.get(rec, 0)
            rec.issue_count = issues.get(rec, 0)

    # ------------------------------------------------------------------ HTTP
    def _api_request(self, method: str, path: str, params: dict | None = None, payload: dict | None = None) -> dict:
        self.ensure_one()
        backend = self.sudo()  # api_key is readable by system admins only
        if not backend.api_key:
            raise UserError(self.env._("API key is not configured."))
        url = f"{backend.base_url.rstrip('/')}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {backend.api_key}", "Accept": "application/json",
                   "User-Agent": "odoo-seller-os-connector/19.0"}
        try:
            resp = requests.request(method, url, params=params, json=payload, headers=headers, timeout=TIMEOUT)
        except requests.exceptions.RequestException as e:
            raise UserError(self.env._("Octopus Seller unreachable: %s", e)) from e
        if resp.status_code in (401, 403):
            raise UserError(self.env._("Octopus Seller rejected the API key (HTTP %s).", resp.status_code))
        if resp.status_code == 402:
            raise UserError(self.env._("The Octopus Seller account has no Odoo connection now: its trial or plan has ended."))
        if resp.status_code == 400 and (params or {}).get("cursor"):
            backend.write({"orders_cursor": False, "finance_cursor": False})  # start this pass again next time
        if not resp.ok:
            raise UserError(self.env._("Octopus Seller error %(code)s: %(body)s", code=resp.status_code, body=resp.text[:300]))
        try:
            return resp.json()
        except ValueError as e:  # a page of a proxy or a sign-in screen, not the service
            raise UserError(self.env._("The address answered with something that isn't Octopus Seller's data.")) from e

    def _api_page(self, path: str, params: dict, cursor: str | bool) -> dict:
        data = self._api_request("GET", path, params={**params, "cursor": cursor} if cursor else params)
        if cursor and data.get("next_cursor") == cursor:
            raise UserError(self.env._("Octopus Seller sent the same page twice."))
        return data

    # ------------------------------------------------------------------ buttons
    def action_test_connection(self) -> dict:
        self.ensure_one()
        self._api_request("GET", "/api/v1/health")
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Octopus Seller", "type": "success", "sticky": False,
                           "message": self.env._("Connection successful.")}}

    def action_sync_now(self) -> bool | dict:
        deadline = time.monotonic() + RUN_SECONDS
        if all([backend._sync_all(deadline) for backend in self]):
            return True
        self._continue_soon()
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "Octopus Seller", "type": "info", "sticky": False,
                           "message": self.env._("There is a lot to bring in. The rest continues by itself."),
                           "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    def action_view_logs(self) -> dict:
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": self.env._("Sync Logs"), "res_model": "seller.os.sync.log",
                "view_mode": "list,form", "domain": [("backend_id", "=", self.id)]}

    def action_view_issues(self) -> dict:
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": self.env._("SKU Mapping Issues"),
                "res_model": "seller.os.product.map", "view_mode": "list",
                "domain": [("backend_id", "=", self.id), ("state", "=", "unmatched")]}

    def action_view_fba_stock(self) -> dict:
        self.ensure_one()
        return {**self.env["ir.actions.act_window"]._for_xml_id("seller_os_connector.seller_os_fba_stock_action"),
                "domain": [("backend_id", "=", self.id)]}

    def action_view_returns(self) -> dict:
        self.ensure_one()
        return {**self.env["ir.actions.act_window"]._for_xml_id("seller_os_connector.seller_os_return_action"),
                "domain": [("backend_id", "=", self.id)]}

    # ------------------------------------------------------------------ orchestration
    def _lock_or_skip(self) -> bool:
        """Cron and 'Sync now' must not import the same data twice."""
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(SQL("SELECT id FROM %s WHERE id = %s FOR UPDATE NOWAIT",
                                        SQL.identifier(self._table), self.id))
            return True
        except psycopg2.errors.LockNotAvailable:
            return False

    def _checkpoint(self, deadline: float | None = None) -> None:
        """Saves what is done so far, so a run that is cut off never starts from zero, and stops the run when its time is up."""
        if not modules.module.current_test:
            self.env.cr.commit()
            if not self._lock_or_skip():  # the commit let go of the lock and another run took it
                raise SyncPaused
        if deadline is not None and time.monotonic() > deadline:
            raise SyncPaused

    def _sync_all(self, deadline: float | None = None) -> bool:
        """One run. False when its time was up before everything was in: the next run goes on from there."""
        self.ensure_one()
        deadline = deadline or time.monotonic() + RUN_SECONDS
        if not self._lock_or_skip():
            return True
        Log = self.env["seller.os.sync.log"].sudo()
        failed_before = Log.search([("backend_id", "=", self.id)], limit=1).state == "failed"
        # the lock is ours, so a run still marked as running was cut off by a restart or a time limit
        Log.search([("backend_id", "=", self.id), ("state", "=", "running")]).state = "more"
        backend = self.sudo().with_company(self.company_id).with_context(tracking_disable=True, mail_create_nolog=True)
        log, finished, problem = Log.create({"backend_id": self.id}), True, None
        backend.last_run = fields.Datetime.now()
        try:
            backend._checkpoint()
            backend._sync_orders(log, deadline)
            if backend.auto_validate_delivery or backend.fba_warehouse_id:
                backend._validate_shipped_deliveries(log, deadline)
            if backend.auto_invoice:
                backend._invoice_shipped_orders(log, deadline)
            if backend.book_finance:
                backend._sync_finance(log, deadline)
            backend._sync_lists(log)
            log.state = "partial" if log.error_count else "success"
        except SyncPaused:
            finished = False
            log.state = "more"
        except UserError as e:
            problem = str(e)
        except Exception as e:  # noqa: BLE001 - the other companies' backends still have to run
            _logger.exception("Octopus Seller: sync of backend %s stopped", self.id)
            if not modules.module.current_test:
                self.env.cr.rollback()
            problem = self.env._("Unexpected error: %s", e)
        if problem:
            log.write({"state": "failed", "message": (log.message or "") + problem})
            if not failed_before:  # once, not every 15 minutes
                self.message_post(body=self.env._("Sync failed: %s", problem))
        log.date_end = fields.Datetime.now()
        return finished

    @api.model
    def _cron_sync_all(self) -> None:
        deadline = time.monotonic() + RUN_SECONDS
        backends = self.search([("active", "=", True)], order="last_run asc nulls first, id")  # the longest waiting first
        more = False
        for done, backend in enumerate(backends, 1):
            if done > 1 and time.monotonic() > deadline:
                more = True
                break
            more |= not backend._sync_all(deadline)
            # remaining must reach 0, otherwise the cron runner calls this job again in a tight loop
            self.env["ir.cron"]._commit_progress(1, remaining=len(backends) - done)
        if more:
            self._continue_soon()
        self.env["ir.cron"]._commit_progress(0, remaining=0)

    def _continue_soon(self) -> None:
        cron = self.env.ref("seller_os_connector.ir_cron_seller_os_sync", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def _market_tz(self):
        # pytz as Odoo itself does: Python's zoneinfo finds no time zones on Windows
        return pytz.timezone(MARKET_TZ.get(self.company_id.currency_id.name, "UTC"))

    def _local_day(self, value):
        """The day an order counts in where the store sells: Amazon's times are in UTC."""
        return pytz.utc.localize(fields.Datetime.to_datetime(value)).astimezone(self._market_tz()).date()

    def _start_of_day(self, day) -> datetime:
        return self._market_tz().localize(datetime(day.year, day.month, day.day)).astimezone(pytz.utc).replace(tzinfo=None)

    # ------------------------------------------------------------------ products
    def _resolve_product(self, line: dict, log):
        sku = line["sku"]
        Map = self.env["seller.os.product.map"]
        mapping = Map.search([("backend_id", "=", self.id), ("sku", "=", sku)], limit=1)
        if mapping.product_id:
            return mapping.product_id
        vals = {"asin": line.get("asin"), "title": line.get("title"), "last_price": line.get("price") or 0.0}
        products = self.env["product.product"].search(
            [("default_code", "=", sku), ("company_id", "in", [self.company_id.id, False])], limit=2)
        product = products if len(products) == 1 else self.env["product.product"]
        if not product and self.auto_create_product and not products:
            qty = line.get("qty") or 1
            product = self.env["product.product"].create({
                "name": line.get("title") or sku, "default_code": sku, "type": "consu", "is_storable": True,
                "list_price": (line.get("price") or 0.0) / qty, "sale_ok": True, "company_id": self.company_id.id,
            })
        if mapping:
            mapping.write({**vals, "product_id": product.id or False})
        else:
            Map.create({**vals, "backend_id": self.id, "sku": sku, "product_id": product.id or False})
        return product

    def _products_by_sku(self, skus: set) -> dict:
        """The product of each SKU: the one it is mapped to, else the only one with the SKU as its internal reference."""
        product_of = {m.sku: m.product_id for m in self.env["seller.os.product.map"].search(
            [("backend_id", "=", self.id), ("sku", "in", list(skus)), ("product_id", "!=", False)])}
        by_code = defaultdict(lambda: self.env["product.product"])
        for product in self.env["product.product"].search([("default_code", "in", list(skus - product_of.keys())),
                                                           ("company_id", "in", [self.company_id.id, False])]):
            by_code[product.default_code] |= product
        return product_of | {code: product for code, product in by_code.items() if len(product) == 1}

    def _retry_unmatched(self) -> None:
        """A product given the SKU as its internal reference since the last sync settles the mapping issue by itself."""
        for mapping in self.env["seller.os.product.map"].search([("backend_id", "=", self.id), ("state", "=", "unmatched")]):
            products = self.env["product.product"].search(
                [("default_code", "=", mapping.sku), ("company_id", "in", [self.company_id.id, False])], limit=2)
            if len(products) == 1:
                mapping.product_id = products
        if not self.env["seller.os.product.map"].search_count([("backend_id", "=", self.id), ("state", "=", "unmatched")], limit=1):
            self._read_waiting_orders_again()  # also when the last sync itself created the product

    def _read_waiting_orders_again(self) -> None:
        """A SKU was mapped: orders left out because of it are only sent again when read from their own date."""
        for backend in self.sudo():
            waiting = backend.orders_waiting_from
            if waiting:  # for the next pass: this can come in the middle of one, or before one that reads everything
                backend.write({"orders_retry_from": min(backend.orders_retry_from or waiting, waiting),
                               "orders_waiting_from": False})

    # ------------------------------------------------------------------ orders
    def _prepare_order_lines(self, data: dict, log) -> list:
        lines, missing, booked = [], [], 0.0
        digits, currency = self.env["decimal.precision"].precision_get("Product Price"), self.company_id.currency_id
        for line in data.get("lines", []):
            qty = line.get("qty") or 0
            if qty <= 0:
                continue
            product = self._resolve_product(line, log)
            if not product:
                missing.append(line)
                continue
            unit = round((line.get("price") or 0.0) / qty, digits)
            booked += currency.round(unit * qty)
            lines.append(Command.create({
                "product_id": product.id, "product_uom_qty": qty, "price_unit": unit,
                "tax_ids": [Command.set(self.tax_ids.ids)],
            }))
        if missing:
            raise UnmappedSkuError(self.env._("Unmapped SKU(s): %s", ", ".join(m["sku"] for m in missing)), missing)
        # what the buyer paid beyond the lines: shipping, or a discount when it is less. The order's total is Amazon's
        rest = currency.round((data.get("total") or booked) - booked)
        if rest and not self.shipping_product_id:
            if abs(rest) >= 0.05:
                raise UserError(self.env._("Choose the shipping product on the backend: Amazon's total and the lines "
                                           "differ by %s.", rest))
        elif rest:
            name = self.env._("Rounding") if abs(rest) < 0.05 else self.env._("Amazon shipping") if rest > 0 \
                else self.env._("Amazon discount")
            lines.append(Command.create({"product_id": self.shipping_product_id.id, "product_uom_qty": 1,
                                         "price_unit": rest, "name": name, "tax_ids": [Command.set(self.tax_ids.ids)]}))
        return lines

    def _sync_orders(self, log, deadline: float) -> None:
        if not self.partner_id:
            raise UserError(self.env._("Set the generic customer on the backend first."))
        self._retry_unmatched()
        if not self.orders_cursor:  # a new pass, not the rest of one that stopped halfway
            if self.orders_retry_from and self.last_order_sync:  # a mapped SKU, or a pass that never finished
                self.last_order_sync = min(self.last_order_sync, self.orders_retry_from)
            self.write({"orders_run_start": fields.Datetime.now(), "orders_retry_from": False})
        # 10 min overlap guards against clock skew between Odoo and Octopus Seller; imports are idempotent
        since = fields.Datetime.subtract(self.last_order_sync, minutes=10) if self.last_order_sync else False
        params = {"updated_after": fields.Datetime.to_string(since)} if since else {}
        while True:
            page = self._api_page("/api/v1/orders", params, self.orders_cursor)
            for n, data in enumerate(page.get("items", []), 1):
                self._import_order(data, log)
                if n % CHUNK == 0:  # a page that brings nothing new is read to its end, or every run would start it again
                    self._checkpoint(deadline if log.orders_created else None)
            if not page.get("next_cursor"):
                break
            self.orders_cursor = page["next_cursor"]
            self._checkpoint(deadline)
        # an order that failed isn't sent again by itself: the next pass starts from the oldest one
        self.write({"last_order_sync": min(self.orders_run_start, self.orders_retry_from or self.orders_run_start),
                    "orders_cursor": False, "orders_retry_from": False})
        self._checkpoint()

    def _import_order(self, data: dict, log) -> None:
        # before the start date is looked at: an old order shows the store's currency too, and settlement lines have none
        ours = self.company_id.currency_id.name
        if data.get("currency") and data["currency"] != ours:
            raise UserError(self.env._("Amazon's amounts are in %(amazon)s and this company works in %(ours)s. Use a "
                                       "company in the currency of the Amazon store.", amazon=data["currency"], ours=ours))
        order = self.env["sale.order"].search([("seller_os_backend_id", "=", self.id),
                                               ("seller_os_external_id", "=", data["amazon_order_id"])], limit=1)
        if not order and self.import_orders_since and self._local_day(data["purchase_date"]) < self.import_orders_since:
            return
        at = fields.Datetime.to_datetime(data.get("last_update") or data["purchase_date"])
        try:
            with self.env.cr.savepoint():
                self._upsert_order(order, data, log)
        except UnmappedSkuError as e:
            log._add_error(f"{data['amazon_order_id']}: {e}")
            self.orders_waiting_from = min(self.orders_waiting_from or at, at)
            for line in e.lines:  # the savepoint rolled the mapping rows back; record them for the user
                self._resolve_product(line, log)
        except Exception as e:  # noqa: BLE001 - one bad order must not stop the batch
            log._add_error(f"{data['amazon_order_id']}: {e}")
            self.orders_retry_from = min(self.orders_retry_from or at, at)

    def _upsert_order(self, order, data: dict, log) -> None:
        status = data["status"]
        if not order and status in ("Canceled", "Pending"):
            return  # never materialise orders that were cancelled before we saw them, or aren't placed yet
        vals = {
            "partner_id": self.partner_id.id, "company_id": self.company_id.id,
            "team_id": self.team_id.id or False, "client_order_ref": data["amazon_order_id"],
            "origin": "Amazon", "date_order": data["purchase_date"],
            "seller_os_backend_id": self.id, "seller_os_external_id": data["amazon_order_id"],
            "seller_os_status": status,
            "pricelist_id": False,  # the prices are Amazon's, in the company's currency
        }
        by_amazon = vals["seller_os_fba"] = data.get("fulfillment_channel") == "AFN"
        warehouse = (by_amazon and self.fba_warehouse_id) or self.warehouse_id
        if warehouse:
            vals["warehouse_id"] = warehouse.id
        if not order:
            order = self.env["sale.order"].create({**vals, "order_line": self._prepare_order_lines(data, log)})
            log.orders_created += 1
        elif order.state in ("draft", "sent") and status != "Canceled":
            order.write({**vals, "order_line": [Command.clear()] + self._prepare_order_lines(data, log)})
            log.orders_updated += 1
        elif order.seller_os_status != status:
            order.seller_os_status = status
        if order.seller_os_fba != by_amazon:  # one from before Odoo asked; it stays in the warehouse it was confirmed in
            order.seller_os_fba = by_amazon
        if status == "Shipped" and not order.seller_os_shipped_at:
            order.seller_os_shipped_at = data.get("last_update") or data["purchase_date"]

        if status == "Canceled" and order.state != "cancel":
            if order.locked:
                order.action_unlock()
            order._action_cancel()
            log.orders_cancelled += 1
        elif status in ("Shipped", "Unshipped", "PartiallyShipped") and self.auto_confirm_shipped \
                and order.state in ("draft", "sent"):
            order.action_confirm()
            order.date_order = data["purchase_date"]  # action_confirm resets it to now

    def _validate_shipped_deliveries(self, log, deadline: float) -> None:
        """Close open outgoing pickings of orders Amazon reports as Shipped. Runs every sync, so it also
        catches orders imported before the option was enabled. Without the option only those that left Amazon's own
        warehouse: nobody here hands them over."""
        orders = self.env["sale.order"].search([
            ("seller_os_backend_id", "=", self.id), ("seller_os_status", "=", "Shipped"), ("state", "=", "sale"),
            ("picking_ids.state", "not in", ("done", "cancel")),
        ] + ([] if self.auto_validate_delivery else [("warehouse_id", "=", self.fba_warehouse_id.id)]))
        validated = 0
        for n, order in enumerate(orders, 1):
            pickings = order.picking_ids.filtered(
                lambda p: p.state not in ("done", "cancel") and p.picking_type_code == "outgoing")
            try:
                with self.env.cr.savepoint():
                    for picking in pickings:
                        self._validate_whole(picking)
                    log.deliveries_validated += len(pickings)
                validated += len(pickings)
            except Exception as e:  # noqa: BLE001 - keep going with the other orders
                log._add_error(f"{order.client_order_ref} delivery: {e}")
            if n % CHUNK == 0:  # deliveries that only fail must not keep the invoices and settlements waiting
                self._checkpoint(deadline if validated else None)
                if time.monotonic() > deadline:
                    break
        self._checkpoint()

    @api.model
    def _validate_whole(self, picking) -> None:
        """All that the transfer asks for is done, by the user it comes with."""
        for move in picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel")):
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True, skip_sms=True, skip_expired=True).button_validate()

    def _invoice_whole(self, order):
        """The posted invoice of a shipped order; none while a part of it can't be invoiced yet, as its settlement pays all of it."""
        lines = order.order_line.filtered(lambda line: not line.display_type)
        for line in lines:
            if line.product_id == self.shipping_product_id and line.qty_delivered_method == "manual" and not line.qty_delivered:
                line.qty_delivered = line.product_uom_qty  # Amazon shipped it; nobody else will say so
        if any(line.qty_to_invoice < line.product_uom_qty for line in lines):
            return self.env["account.move"]
        ctx = {"default_journal_id": self.invoice_journal_id.id} if self.invoice_journal_id else {}
        moves = order.with_context(**ctx)._create_invoices(final=True)
        moves.write({"invoice_date": self._local_day(order.date_order)})
        moves.action_post()
        return moves

    def _invoice_shipped_orders(self, log, deadline: float) -> None:
        orders = self.env["sale.order"].search([
            ("seller_os_backend_id", "=", self.id), ("seller_os_status", "=", "Shipped"), ("state", "=", "sale"),
            ("invoice_status", "=", "to invoice"),
        ] + ([("date_order", ">=", self._start_of_day(self.invoice_orders_since))] if self.invoice_orders_since else []))
        # once per order: one that was credited or canceled goes back to "to invoice" and is the accountant's
        orders = orders.filtered(lambda o: not o.invoice_ids)
        booked = set(self.env["seller.os.transaction"].search([
            ("backend_id", "=", self.id), ("kind", "=", "sale"), ("move_id", "!=", False), ("on_invoice", "=", False),
            ("order_ref", "in", orders.mapped("seller_os_external_id")),
        ]).mapped("order_ref"))
        invoiced = 0
        for n, order in enumerate(orders.filtered(lambda o: o.seller_os_external_id not in booked), 1):
            try:
                with self.env.cr.savepoint():
                    moves = self._invoice_whole(order)
                    log.invoices_created += len(moves)
                invoiced += len(moves)
            except Exception as e:  # noqa: BLE001
                log._add_error(f"{order.client_order_ref} invoice: {e}")
            if n % CHUNK == 0:
                self._checkpoint(deadline if invoiced else None)
                if time.monotonic() > deadline:
                    break
        self._checkpoint()

    # ------------------------------------------------------------------ lists: FBA stock and returns
    def _sync_lists(self, log) -> None:
        """What a user looks at and acts on: no stock moves here. A list that fails is a line in the log, the orders and
        settlements before it stay."""
        for name, read in (("FBA stock", self._sync_fba_stock), ("Returns", self._sync_returns)):
            try:
                with self.env.cr.savepoint():
                    read()
            except Exception as e:  # noqa: BLE001
                log._add_error(f"{name}: {e}")

    def _sync_fba_stock(self) -> None:
        """What Amazon holds in its own warehouses."""
        data = self._api_request("GET", "/api/v1/fba-stock", params={"currency": self.company_id.currency_id.name})
        if data.get("read_at"):  # without it nothing is known yet, which isn't the same as nothing there
            self.env["seller.os.fba.stock"]._take(self, data["items"])
            self.fba_read_at = data["read_at"]

    def _sync_returns(self) -> None:
        """What buyers send back or refused, from the first day to read; after that the last weeks again, for their parcels."""
        now, since = fields.Datetime.now(), self.import_orders_since
        if self.returns_read_at:
            since = max(since or date.min, (self.returns_read_at - RETURNS_AGAIN).date())
        params = {"currency": self.company_id.currency_id.name, **({"since": str(since)} if since else {})}
        self.env["seller.os.return"]._take(self, self._api_request("GET", "/api/v1/returns", params=params)["items"], since)
        self.returns_read_at = now

    def _fba_half_done(self, products) -> dict:
        """Units per product that only one side has let go of. Amazon was read a while ago: an order that shipped after that is
        still in its count, and may have left Odoo. One that shipped before is out of its count, and may not have left Odoo."""
        moves = self.env["stock.move"].search([
            ("product_id", "in", products.ids), ("location_dest_id.usage", "=", "customer"),
            ("location_id", "child_of", self.fba_warehouse_id.view_location_id.id),
            ("sale_line_id.order_id.seller_os_backend_id", "=", self.id),
            ("sale_line_id.order_id.seller_os_shipped_at", "!=", False),
            "|", "&", ("state", "=", "done"), ("sale_line_id.order_id.seller_os_shipped_at", ">", self.fba_read_at),
            "&", ("state", "not in", ("done", "cancel")), ("sale_line_id.order_id.seller_os_shipped_at", "<=", self.fba_read_at),
        ]) if self.fba_read_at else self.env["stock.move"]
        units = defaultdict(float)
        for move in moves:
            units[move.product_id.id] += -move.product_qty if move.state == "done" else move.product_qty
        return units

    # ------------------------------------------------------------------ finance
    def _sync_finance(self, log, deadline: float) -> None:
        missing = [f for f in ("journal_id", "clearing_account_id", "sales_account_id", "fee_account_id", "refund_account_id")
                   if not self[f]]
        if missing:
            raise UserError(self.env._("Accounting settings missing: %s", ", ".join(missing)))
        Tx = self.env["seller.os.transaction"]
        # posted_after filters on Amazon's posted date, and Octopus Seller can store a row days after it: late events, a new
        # account, one that had stopped for a while. So the newest row we have counts, not the time of the last run, with
        # 3 days before it read again; rows already imported are dropped below
        newest = Tx.search([("backend_id", "=", self.id)], order="date desc", limit=1).date
        start = fields.Date.subtract(newest, days=3) if newest and self.last_finance_sync else self.import_orders_since
        params = {"posted_after": f"{start} 00:00:00"} if start else {}
        if not self.finance_cursor:
            self.finance_run_start = fields.Datetime.now()
        first_day = str(self.import_orders_since or "")
        while True:
            page = self._api_page("/api/v1/transactions", params, self.finance_cursor)
            rows = {r["external_id"]: r for r in page.get("items", []) if r["date"] >= first_day}
            known = set(Tx.search([("backend_id", "=", self.id), ("external_id", "in", list(rows))]).mapped("external_id"))
            new = Tx.create([{"backend_id": self.id, "external_id": key, "date": r["date"], "kind": r["kind"],
                              "amount": r["amount"], "order_ref": r.get("order_id"), "sku": r.get("sku")}
                             for key, r in rows.items() if key not in known])
            log.transactions_imported += len(new)
            if not page.get("next_cursor"):
                break
            self.finance_cursor = page["next_cursor"]
            self._checkpoint(deadline)
        self.write({"last_finance_sync": self.finance_run_start, "finance_cursor": False})
        self._checkpoint()
        self._book_pending_transactions(log, deadline)  # a day is booked only once all its rows are in

    def _book_pending_transactions(self, log, deadline: float) -> None:
        pending = self.env["seller.os.transaction"].search([
            ("backend_id", "=", self.id), ("move_id", "=", False), ("date", "<", (fields.Datetime.now() - DAY_CLOSED).date())])
        by_day = defaultdict(lambda: self.env["seller.os.transaction"])
        for tx in pending:
            by_day[tx.date] |= tx
        for n, (day, txs) in enumerate(sorted(by_day.items()), 1):
            try:
                with self.env.cr.savepoint():
                    log.moves_created += len(self._create_day_move(day, txs))
            except Exception as e:  # noqa: BLE001 - e.g. lock date; keep other days going
                log._add_error(f"{day}: {e}")
            if n % 10 == 0:  # days that only fail must not keep the ones after them waiting
                self._checkpoint(deadline if log.moves_created else None)

    def _create_day_move(self, day, txs):
        cur = self.company_id.currency_id
        receivable = self.partner_id.with_company(self.company_id).property_account_receivable_id
        accounts = {"sale": self.sales_account_id, "fee": self.fee_account_id,
                    "refund": self.refund_account_id, "account_fee": self.fee_account_id}
        # an order with a posted invoice has its revenue there, so its settlement pays the customer's balance instead;
        # the same for a refund with a posted credit note
        orders = self.env["sale.order"].search([("seller_os_backend_id", "=", self.id), ("seller_os_external_id", "in",
                                                list(set(txs.mapped("order_ref")) - {False}))])
        posted = {kind: set(orders.filtered(lambda o: o.invoice_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == move_type)).mapped("seller_os_external_id"))
            for kind, move_type in (("sale", "out_invoice"), ("refund", "out_refund"))}
        on_invoice = txs.filtered(lambda t: t.order_ref in posted.get(t.kind, ()))
        labels = {"sale": "sales", "fee": "fees", "refund": "refunds", "account_fee": "account fees"}
        lines = []
        for kind in ("sale", "fee", "refund", "account_fee"):
            of_kind = txs.filtered(lambda t: t.kind == kind)
            for account, part in ((accounts[kind], of_kind - on_invoice), (receivable, of_kind & on_invoice)):
                total = cur.round(sum(part.mapped("amount")))
                if cur.is_zero(total):
                    continue
                lines.append(Command.create({"account_id": account.id, "name": f"Amazon {labels[kind]} {day}",
                                             "partner_id": self.partner_id.id if account == receivable else False,
                                             "debit": -total if total < 0 else 0.0, "credit": total if total > 0 else 0.0}))
        net = cur.round(sum(txs.mapped("amount")))
        if not lines:  # Amazon sends lines of 0.00 too: they wait for one of that day with an amount
            return self.env["account.move"]
        if not cur.is_zero(net):
            lines.append(Command.create({"account_id": self.clearing_account_id.id, "partner_id": self.partner_id.id,
                                         "name": f"Amazon settlement {day}",
                                         "debit": net if net > 0 else 0.0, "credit": -net if net < 0 else 0.0}))
        keys = self.env["account.move"].search([("seller_os_backend_id", "=", self.id),
                                                ("seller_os_key", "=like", f"{day}#%")]).mapped("seller_os_key")
        seq = max((int(key.split("#")[1]) for key in keys), default=0) + 1  # one of the day's entries may have been deleted
        move = self.env["account.move"].create({
            "move_type": "entry", "journal_id": self.journal_id.id, "date": day, "company_id": self.company_id.id,
            "ref": f"Amazon settlement {day}", "seller_os_backend_id": self.id, "seller_os_key": f"{day}#{seq}",
            "line_ids": lines,
        })
        move.action_post()
        txs.move_id = move
        on_invoice.on_invoice = True
        return move
