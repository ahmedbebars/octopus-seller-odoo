# Amazon Orders Connector for Odoo 20

Amazon Egypt, Saudi Arabia and UAE orders, deliveries and settlements in Odoo, every 15 minutes, through an
[Octopus Seller](https://seller.octopus-networks.com/en/odoo) account.

![Amazon orders in Odoo](seller_os_connector/static/description/orders.png)

This branch is for Odoo 20. The Odoo 19 version is on the branch [19.0](https://github.com/ahmedbebars/octopus-seller-odoo/tree/19.0).

## Needs an Octopus Seller account

Octopus Seller is an online service that connects to Amazon with the seller's approval. This module reads orders and
settlements from it. The first 14 days are free, without a card. After that the Odoo connection is part of the paid Pro
plan. The module itself is free and open source.

## What it does

- **Orders:** each Amazon order becomes a confirmed sales order with its Amazon number, status, lines, prices and shipping. If it is canceled on Amazon, it is canceled in Odoo.
- **Stock:** when Amazon reports an order as shipped, its delivery can be validated for you, from the warehouse you chose. A customer invoice is optional.
- **Returns:** what buyers send back and the parcels they refuse are in one list, with Amazon's reason. When the goods reach you, one click makes the return of that order's delivery in Odoo, at the cost they left with. Nothing goes back in stock by itself, and the refund comes from Amazon's settlements. Orders Amazon ships itself aren't in the list: their returns go back to Amazon's warehouses.
- **Goods at Amazon (FBA):** choose an Odoo warehouse for the goods Amazon keeps. Orders Amazon ships itself leave from it, and a list shows per SKU what Amazon holds, what Odoo has and the difference. Odoo's stock there is set to Amazon's count only when you select products and press the button.
- **Accounting:** one balanced journal entry for each day of settlements, made the next morning, with sales, Amazon fees and refunds on your own accounts, against a clearing account you reconcile with the bank.
- **Large stores:** a long import saves as it goes and continues by itself in the background.
- **Products:** matched by SKU. An unknown SKU waits in SKU Mapping; its orders come in once you choose the product.

## Install

1. Create an Octopus Seller account and connect your Amazon store.
2. Copy `seller_os_connector` into your addons path (your own server or Odoo.sh), update the apps list and install **Amazon Orders Connector**. It uses Sales, Inventory and Invoicing.
3. In Octopus Seller, open Settings and create a key for Odoo.
4. In Odoo, open Octopus Seller › Configuration › Backends and create a backend with that key. Choose the customer, warehouse, shipping product, taxes and accounts. It starts from today unless you pick an earlier date.
5. Press Test Connection, then Sync Now.

The guide with every field is in the help center of your Octopus Seller account. Try it first on a copy of your database.

## What data moves

- **From Octopus Seller to Odoo:** Amazon order numbers, dates, status, products, quantities, amounts and settlement lines. Returns with their reason and tracking number. The units Amazon holds of each SKU in its warehouses (FBA). No buyer names, addresses or phone numbers.
- **From Odoo to Octopus Seller:** the key you entered, the dates to read from and the currency of your company. Nothing else from your database.
- The module contacts the service only after you create a backend and enter a key. Your Amazon credentials never enter Odoo, and the module changes nothing on Amazon.

[Privacy policy](https://seller.octopus-networks.com/en/privacy)

## Tests

```
odoo -d test -i seller_os_connector --test-tags /seller_os_connector --stop-after-init
```

## Support

[support@octopus-networks.com](mailto:support@octopus-networks.com), in English or Arabic. Please don't put keys or order details in public issues.

## License

[LGPL-3](COPYING.LESSER). Made by Octopus Networks. Amazon is a trademark of Amazon.com, Inc. or its affiliates; this
module is not made or endorsed by Amazon or by Odoo S.A.
