"""An example plugin with a custom widget: how long it takes to save an amount.

`widget.js` draws the calculator and does its sums in the browser. This code
hands it where to start, and the plain table shown wherever a widget isn't.
Someone who can edit the workspace can save the plan they worked out: the
`save` action keeps it in the plugin's store (ADR 0118), and from then on
everyone in the workspace starts from it.
"""

import math

#: Where the plan is kept in the plugin's store.
PLAN = "plan"
#: Where everyone starts until someone saves a plan.
START = {"goal": 10_000, "have": 0, "monthly": 500, "growth": 4}
#: Longer than this and the answer is "more than 100 years".
MOST_MONTHS = 1200

WORDS = {
    "en": {
        "goal": "To reach", "have": "Already saved", "monthly": "Each month", "time": "Takes", "growth": "Growth a year",
        "years": ("{} year", "{} years"), "months": ("{} month", "{} months"), "and": " and ",
        "never": "More than 100 years", "refused": "These numbers can't be saved. Check the amounts and try again.",
    },
    "pt": {
        "goal": "Para chegar a", "have": "Já guardado", "monthly": "Por mês", "time": "Leva", "growth": "Rendimento ao ano",
        "years": ("{} ano", "{} anos"), "months": ("{} mês", "{} meses"), "and": " e ",
        "never": "Mais de 100 anos", "refused": "Esses números não podem ser salvos. Confira os valores e tente de novo.",
    },
}


class Refused(Exception):
    """What the person can put right: Securo shows this text as it is."""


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
    if months is None:
        return words["never"]
    years, rest = divmod(months, 12)
    parts = [words[unit][count != 1].format(count) for unit, count in (("years", years), ("months", rest)) if count]
    return words["and"].join(parts)


def saved_plan(context):
    """The plan everyone starts from, and the version it was saved as (None before anyone saved one)."""
    found = context.store.entry(PLAN)
    if found is None:
        return dict(START), None
    # A plan an older release saved may lack a field this one has: it starts from there instead of failing.
    kept = found["value"] if isinstance(found["value"], dict) else {}
    return {**START, **{name: kept[name] for name in START if name in kept}}, found["version"]


def checked(plan, words):
    """The plan the widget sent, or Refused: it comes from a browser, so nothing in it is trusted."""
    if not isinstance(plan, dict):
        raise Refused(words["refused"])
    numbers = {name: plan.get(name) for name in START}
    if not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) for value in numbers.values()):
        raise Refused(words["refused"])
    if not (0 < numbers["goal"] <= 1e12 and 0 <= numbers["have"] <= 1e12 and 0 <= numbers["monthly"] <= 1e12 and 0 <= numbers["growth"] <= 100):
        raise Refused(words["refused"])
    return numbers


class Plugin:
    def view(self, params, context):
        words = WORDS["pt" if params["lang"].startswith("pt") else "en"]
        plan, version = saved_plan(context)
        return {
            "blocks": [{
                "type": "custom",
                "script": "calculator",
                "height": 390,
                # The version goes back with a save: if someone saved after this was read, Securo saves nothing.
                "data": {**plan, "version": version, "today": params["today"]},
                "fallback": {
                    "type": "table",
                    "columns": [
                        {"key": "monthly", "label": words["monthly"], "format": "currency"},
                        {"key": "have", "label": words["have"], "format": "currency"},
                        {"key": "goal", "label": words["goal"], "format": "currency"},
                        {"key": "growth", "label": words["growth"], "format": "percent"},
                        {"key": "time", "label": words["time"], "format": "text"},
                    ],
                    "rows": [
                        {
                            "monthly": monthly, "have": plan["have"], "goal": plan["goal"], "growth": plan["growth"],
                            "time": spell(months_to_reach(plan["goal"], plan["have"], monthly, plan["growth"]), words),
                        }
                        for monthly in (plan["monthly"] / 2, plan["monthly"], plan["monthly"] * 2)
                    ],
                },
            }]
        }

    def widget(self, params, context):
        return self.view(params, context)

    def report(self, params, context):
        return self.view(params, context)

    def action(self, params, context):
        """`save`: keep the plan the widget sends, from the version it was drawn with."""
        words = WORDS["pt" if params["lang"].startswith("pt") else "en"]
        sent = params["args"] if isinstance(params["args"], dict) else {}
        version = sent.get("version")
        if params["action"] != "save" or (version is not None and not isinstance(version, str)):
            raise Refused(words["refused"])
        context.store.set(PLAN, checked(sent.get("plan"), words), version=version)
        return {"saved": True}


plugin = Plugin()
