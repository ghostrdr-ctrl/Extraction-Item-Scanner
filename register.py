"""Ring-up logic: a running sale with per-tax-level totals.

No GUI here so it can be tested on its own. Money is kept in ``Decimal`` and
each tax is rounded half-up to the cent once, on the total taxable amount for
that tax, the way a register prints it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from item_index import Department, Item, TaxStrategy

CENT = Decimal("0.01")


def money(value) -> Decimal:
    """Round any number to cents, half-up."""
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def pct_text(rate: float) -> str:
    """0.0775 -> "7.75%"."""
    return f"{rate * 100:.4f}".rstrip("0").rstrip(".") + "%"


@dataclass
class SaleLine:
    description: str
    unit_price: Decimal
    qty: int = 1
    tax: TaxStrategy | None = None
    item: Item | None = None
    department: str = ""  # department code, for open department sales and items

    @property
    def amount(self) -> Decimal:
        return money(self.unit_price * self.qty)

    @property
    def tax_label(self) -> str:
        if self.tax is None:
            return "no rate"
        return pct_text(self.tax.rate) if self.tax.levels else "no tax"


@dataclass
class TaxLine:
    label: str
    taxable: Decimal
    amount: Decimal


@dataclass
class Totals:
    subtotal: Decimal = Decimal("0.00")
    taxes: list[TaxLine] = field(default_factory=list)

    @property
    def tax_total(self) -> Decimal:
        return sum((t.amount for t in self.taxes), Decimal("0.00"))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.tax_total


class Sale:
    def __init__(self) -> None:
        self.lines: list[SaleLine] = []

    def __len__(self) -> int:
        return len(self.lines)

    def add_item(self, item: Item, tax: TaxStrategy | None,
                 price: float | Decimal | None = None, qty: int = 1) -> int:
        """Add *item* (merging with an identical line). Returns the line index."""
        unit = money(item.price if price is None else price)
        for i, line in enumerate(self.lines):
            if line.item is item and line.unit_price == unit:
                line.qty += qty
                return i
        self.lines.append(SaleLine(
            description=item.description or item.item_id or "(item)",
            unit_price=unit, qty=qty, tax=tax, item=item, department=item.department,
        ))
        return len(self.lines) - 1

    def add_department(self, dept: Department, amount, tax: TaxStrategy | None,
                       qty: int = 1) -> int:
        """Open department sale (a department key with a keyed-in amount)."""
        self.lines.append(SaleLine(
            description=f"DEPT {dept.label}", unit_price=money(amount), qty=qty,
            tax=tax, department=dept.code,
        ))
        return len(self.lines) - 1

    def set_qty(self, index: int, qty: int) -> None:
        if qty <= 0:
            self.void(index)
        else:
            self.lines[index].qty = qty

    def void(self, index: int) -> None:
        del self.lines[index]

    def clear(self) -> None:
        self.lines.clear()

    def totals(self, charge_tax: bool = True) -> Totals:
        out = Totals(subtotal=sum((ln.amount for ln in self.lines), Decimal("0.00")))
        if not charge_tax:
            return out
        # Group taxable amounts by tax level: two strategies sharing a level
        # (same id and rate) are one tax on the receipt.
        groups: dict[tuple[str, float], list] = {}
        order: list[tuple[str, float]] = []
        for ln in self.lines:
            if ln.tax is None:
                continue
            for lv in ln.tax.levels:
                if lv.rate == 0:
                    continue
                key = (lv.level_id, lv.rate)
                if key not in groups:
                    groups[key] = [lv, Decimal("0.00")]
                    order.append(key)
                groups[key][1] += ln.amount
        for key in order:
            lv, taxable = groups[key]
            if lv.minimum_taxable and taxable < money(lv.minimum_taxable):
                continue
            amount = money(taxable * Decimal(str(lv.rate)))
            name = lv.description or "Tax"
            out.taxes.append(TaxLine(f"{name} {pct_text(lv.rate)}", taxable, amount))
        return out
