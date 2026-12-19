"""Size batches from receipts. No world, model, input device or graph dependencies."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Balance:
    stock: tuple
    used: int
    limit: int

    @property
    def space(self):
        return self.limit - self.used


@dataclass(frozen=True)
class Receipt:
    cost: tuple
    slots: int

    @classmethod
    def measure(cls, before, after):
        cost = tuple(max(0, a - b) for a, b in zip(before.stock, after.stock))
        slots = after.used - before.used
        if slots <= 0 or not any(cost):
            raise ValueError("No paid reservation observed")
        return cls(cost, slots)

    def funded(self, balance):
        return min(int(have // price) for have, price in zip(balance.stock, self.cost) if price)

    def deficit(self, balance, copies):
        return tuple(max(0, copies * price - have) for have, price in zip(balance.stock, self.cost))

    def plan(self, balance, *, income=(), expandable=False, collecting=False):
        """Prefer already funded work. Only project replenishment witnessed during a constraint."""
        funded = self.funded(balance)
        places = int(balance.space // self.slots)
        if not places and funded and expandable:
            return "expand", funded
        if places <= 0:
            return "release", 0
        future = (
            places
            if income and all(not gap or gain > 0 for gap, gain in zip(self.deficit(balance, places), income))
            else min(places, funded)
        )
        if funded:
            return "reserve", future
        if collecting:
            return "observe", 1
        return ("replenish", future) if future else ("release", 0)
