"""An example plugin with a custom widget: how long it takes to save an amount.

`widget.js` draws the calculator and does its sums in the browser. This code
hands it where to start, and the plain table shown wherever a widget isn't.
"""

GOAL = 10_000
MONTHLY = 500
GROWTH = 4  # percent a year
#: Longer than this and the answer is "more than 100 years".
MOST_MONTHS = 1200

WORDS = {
    "en": {
        "goal": "To reach", "monthly": "Each month", "time": "Takes", "growth": "Growth a year",
        "years": ("{} year", "{} years"), "months": ("{} month", "{} months"), "and": " and ",
    },
    "pt": {
        "goal": "Para chegar a", "monthly": "Por mês", "time": "Leva", "growth": "Rendimento ao ano",
        "years": ("{} ano", "{} anos"), "months": ("{} mês", "{} meses"), "and": " e ",
    },
}


def months_to_reach(goal, have, monthly, growth):
    """Months until the savings reach the goal, or None when that takes over 100 years.

    `widget.js` has the same sum. Floats are fine for an estimate like this one.
    """
    months = 0
    while have < goal:
        months += 1
        if months > MOST_MONTHS:
            return None
        have = have * (1 + growth / 1200) + monthly
    return months


def spell(months, words):
    years, rest = divmod(months, 12)
    parts = [words[unit][count != 1].format(count) for unit, count in (("years", years), ("months", rest)) if count]
    return words["and"].join(parts)


class Plugin:
    def view(self, params):
        words = WORDS["pt" if params["lang"].startswith("pt") else "en"]
        return {
            "blocks": [{
                "type": "custom",
                "script": "calculator",
                "height": 330,
                "data": {"goal": GOAL, "monthly": MONTHLY, "growth": GROWTH, "today": params["today"]},
                "fallback": {
                    "type": "table",
                    "columns": [
                        {"key": "monthly", "label": words["monthly"], "format": "currency"},
                        {"key": "goal", "label": words["goal"], "format": "currency"},
                        {"key": "growth", "label": words["growth"], "format": "percent"},
                        {"key": "time", "label": words["time"], "format": "text"},
                    ],
                    "rows": [
                        {
                            "monthly": monthly, "goal": GOAL, "growth": GROWTH,
                            "time": spell(months_to_reach(GOAL, 0, monthly, GROWTH), words),
                        }
                        for monthly in (MONTHLY // 2, MONTHLY, MONTHLY * 2)
                    ],
                },
            }]
        }

    def widget(self, params, context):
        return self.view(params)

    def report(self, params, context):
        return self.view(params)


plugin = Plugin()
