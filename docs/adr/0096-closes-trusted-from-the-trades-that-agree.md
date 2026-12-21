# 0096. A fill trusts a source's closes back to the trades that agree with them, in date order

- Status: Accepted
- Date: 2026-12-16
- Origin: #2504 (Finnair through two rights issues)
- Amends: [0080](0080-filled-in-holding-values.md)

## Context

ADR 0080 checks a fill's closes against the trades' prices together, by their median, so a lot bought at a discount does not refuse a fill. That assumes a source's closes are either right or wrong for the whole gap.

They can be right after a day and wrong before it. Yahoo lowers every close before a rights issue sold at a discount, smoothly, with no jump on any day, and does not report the event as a split, so nothing undoes it. Finnair (`FIA1S.HE`) went through two such issues and a reverse split: its October 2018 close comes back at 0.22 € where people paid about 7 €. The median then answers one of two wrong things:

- with only the old trades, `mismatch`, telling the person to check trades that are right;
- with more trades after the event than before it, the newer trades outvote the older ones, the check passes, and every day before the event is stored at a price 30 times too low, with nothing said.

## Decision

- **The trades are read in date order.** The closes are trusted from the earliest trade that agrees with its own close and from which the trades, together (their median, as in ADR 0080), agree too. A disagreeing trade with agreeing ones only after it may stand before such an event, which falls somewhere between the two, and nothing in the closes says where, so nothing before the trusted trade is filled. A lot bought at a discount between agreeing ones changes nothing.
- **When no trade agrees**, the closes are trusted from the first value on, which agrees (it is checked first): nothing is filled.
- **The answer says so.** A fill that leaves out days for this reason answers `trades_disagree` with the day it is trusted from (`checked_from`), after storing the days from it on. Another click answers the same, whatever was stored before, while the stretch before that day is still a gap (ADR 0080: at least a week). The message names the day and says the source has likely adjusted its older prices for an event it does not report as a split, if the trades are right. `mismatch` remains for a first value, an earlier fill or a split that disagrees.
- **The answer is the symbol's.** For a holding whose symbol is picked in the dialog, no trade agreeing may only mean the wrong symbol was picked: the row stays open for another pick. A fill's answer stands while the symbol it was given for is picked, and only then: another pick has none until it is filled, and going back shows it again, with no fill offered for a symbol whose answer is `trades_disagree`.
- **The answer is read before it goes.** The dialog stays open on it, and stays mounted while open even when the fill took the notice that opened it away (on Performance, a holding with filled-in values leaves the notice).
- The other checks of ADR 0080 are unchanged.

## Consequences

- A holding through an event a source adjusts for without reporting it is filled after the event, or not at all, never with the adjusted prices.
- A holding whose first lot was bought well below the market (an employee plan) is filled from its next trade, not its first: nothing can tell such a lot from an unreported event.
- The stretch before the trusted day, when it spans a week or more, is still the gap offered, so the holding keeps its "can be filled in" notice, and a click gives the same answer. Values filled in before this change from adjusted closes stay until removed.

## Enforced by

`backend/tests/test_price_history_backfill.py`: closes lowered before an unreported event trusted only from the first agreeing trade, though the newer trades outnumber the older; a discounted lot between agreeing ones keeping the whole gap, and the same lot first moving the start; the Finnair case end to end (nothing filled with only the 2018 buy, filled from a buy after the rights issues, the same answer on another click); a symbol no trade agrees with storing nothing. `frontend/src/components/price-history-fill.test.tsx`: the answer names the day and keeps the dialog open, also once the notice goes; another symbol can be picked and filled after it, and the first one's answer comes back with it.
