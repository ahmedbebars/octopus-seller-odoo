{
    "name": "Amazon Orders Connector",
    "version": "19.0.1.4.0",
    "category": "Sales",
    "summary": "Amazon connector for Amazon Egypt, Amazon Saudi Arabia and Amazon UAE: orders, deliveries and Amazon settlements in Odoo, through an Octopus Seller account",
    "description": """
Brings Amazon orders and settled transactions from an Octopus Seller account into Odoo, and shows what Amazon holds of your
goods in its own warehouses (FBA) next to an Odoo warehouse of its own. Lists what buyers send back or refuse, with the reason,
and puts it back in stock when you say so.

External service: the module needs an Octopus Seller account (an online service, free for 14 days, then a paid plan).
Every 15 minutes Odoo asks that service for new orders, settlements, returns and the FBA stock, with the key you enter. It sends the
key, the dates it reads from and your company's currency, nothing else from your database, and nothing at all before you enter a key.
Amazon credentials stay in Octopus Seller. Privacy policy: https://seller.octopus-networks.com/en/privacy
""",
    "author": "Octopus Networks",
    "website": "https://seller.octopus-networks.com/en/odoo",
    "support": "support@octopus-networks.com",
    "images": ["static/description/cover_screenshot.png"],
    "license": "LGPL-3",
    "depends": ["sale_management", "sale_stock", "stock", "account", "mail"],
    "data": [
        "security/seller_os_security.xml",
        "security/ir.model.access.csv",
        "data/ir_cron_data.xml",
        "views/seller_os_sync_log_views.xml",
        "views/seller_os_fba_stock_views.xml",
        "views/seller_os_return_views.xml",
        "views/seller_os_backend_views.xml",
        "views/seller_os_product_map_views.xml",
        "views/sale_order_views.xml",
        "views/menus.xml",
    ],
    "installable": True,
    "application": True,
}
