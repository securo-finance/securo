"""An example plugin whose widget asks its code on the server: what would a price leave in an account?

`widget.js` sends what someone typed to `action`. Securo hands over the
accounts as they are at that moment, so the answer is right even when the
dashboard was opened hours ago.
"""
from decimal import Decimal, InvalidOperation

#: Nothing to pay from: what these hold is owed.
DEBTS = ("credit_card", "loan")

WORDS = {
    "en": {
        "account": "Account", "balance": "Balance", "none": "There is no account to pay from yet.",
        "price": "Type a price above zero.", "gone": "This account isn't there any more. Pick another one.",
    },
    "pt": {
        "account": "Conta", "balance": "Saldo", "none": "Ainda não há conta para pagar.",
        "price": "Digite um preço acima de zero.", "gone": "Essa conta não existe mais. Escolha outra.",
    },
}


class Refused(Exception):
    """Securo shows what an error of this name says to whoever clicked. Of any other error it shows nothing."""


def words(params):
    return WORDS["pt" if params["lang"].startswith("pt") else "en"]


def spendable(params):
    return [account for account in params["data"]["accounts"] if account["type"] not in DEBTS]


class Plugin:
    def widget(self, params, context):
        accounts, text = spendable(params), words(params)
        if not accounts:
            return {"blocks": [{"type": "text", "text": text["none"]}]}
        return {
            "blocks": [{
                "type": "custom",
                "script": "check",
                "height": 230,
                "data": {"accounts": [{"id": a["id"], "name": a["name"], "currency": a["currency"]} for a in accounts]},
                "fallback": {
                    "type": "table",
                    "columns": [
                        {"key": "account", "label": text["account"]},
                        {"key": "balance", "label": text["balance"], "format": "number"},
                        {"key": "currency", "label": ""},
                    ],
                    "rows": [
                        {"account": a["name"], "balance": float(a["balance"]), "currency": a["currency"]} for a in accounts
                    ],
                },
            }]
        }

    def action(self, params, context):
        """Runs `check`, the one action in the manifest. `args` comes from a browser, so nothing about it is certain."""
        text, args = words(params), params["args"]
        account = next((a for a in spendable(params) if a["id"] == args.get("account")), None)
        if account is None:
            raise Refused(text["gone"])
        try:
            price = round(Decimal(str(args.get("price"))), 2)
        except InvalidOperation:
            price = Decimal(0)
        if not (price.is_finite() and price > 0):
            raise Refused(text["price"])
        left = Decimal(str(account["balance"])) - price
        # As text: a float can't hold every amount.
        return {"account": account["name"], "currency": account["currency"], "price": str(price), "left": str(left)}


plugin = Plugin()
