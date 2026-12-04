"""Rule definitions: parse + validate JSON rules, and compile a rule set into an immutable index.

A rule set is validated as a whole; one bad rule rejects the version (see DESIGN §6).
"""
from __future__ import annotations

from dataclasses import dataclass, field

PER_UNIT = ("percent_off", "amount_off")
COMBO = ("buy_x_get_y", "bundle_price")
ORDER = ("spend_threshold",)
RULE_TYPES = PER_UNIT + COMBO + ORDER


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    sku: str | None = None
    category: str | None = None

    def matches(self, sku: str, category: str) -> bool:
        return (self.sku is not None and self.sku == sku) or (
            self.category is not None and self.category == category
        )


@dataclass(frozen=True)
class Slot:
    target: Target
    qty: int


@dataclass(frozen=True)
class Rule:
    id: str
    promo_id: str
    type: str
    priority: int = 0
    group: str | None = None
    stackable: bool = False
    nth_visit: int | None = None
    limit_days: int | None = None
    # per-unit
    target: Target | None = None
    value_bp: int | None = None
    amount: int | None = None
    # combos
    buy: Slot | None = None
    get: Slot | None = None
    items: tuple[Slot, ...] = ()
    price: int | None = None
    # order-level
    threshold: int | None = None

    @property
    def sort_key(self) -> tuple[int, str]:
        """Canonical order everywhere: higher priority first, then lower id."""
        return (-self.priority, self.id)

    @property
    def is_combo(self) -> bool:
        return self.type in COMBO

    def slots(self) -> tuple[Slot, ...]:
        if self.type == "buy_x_get_y":
            return (self.buy, self.get)  # type: ignore[return-value]
        return self.items

    def touches(self, sku: str, category: str) -> bool:
        if self.type in PER_UNIT:
            return self.target.matches(sku, category)  # type: ignore[union-attr]
        if self.type in COMBO:
            return any(s.target.matches(sku, category) for s in self.slots())
        return True  # order-level rules concern every cart


def _int(d: dict, key: str, rid: str, minimum: int = 0, required: bool = True) -> int | None:
    v = d.get(key)
    if v is None:
        if required:
            raise RuleError(f"rule {rid}: '{key}' is required")
        return None
    if not isinstance(v, int) or isinstance(v, bool) or v < minimum:
        raise RuleError(f"rule {rid}: '{key}' must be an integer >= {minimum}")
    return v


def _target(d: dict | None, rid: str) -> Target:
    if not isinstance(d, dict):
        raise RuleError(f"rule {rid}: target must be an object")
    t = Target(sku=d.get("sku"), category=d.get("category"))
    if (t.sku is None) == (t.category is None):
        raise RuleError(f"rule {rid}: target needs exactly one of 'sku' or 'category'")
    return t


def _slot(d: dict | None, rid: str) -> Slot:
    if not isinstance(d, dict):
        raise RuleError(f"rule {rid}: slot must be an object")
    return Slot(target=_target(d.get("target"), rid), qty=_int(d, "qty", rid, minimum=1))  # type: ignore[arg-type]


def parse_rule(d: dict) -> Rule:
    rid = d.get("id")
    if not isinstance(rid, str) or not rid:
        raise RuleError("every rule needs a non-empty string 'id'")
    rtype = d.get("type")
    if rtype not in RULE_TYPES:
        raise RuleError(f"rule {rid}: unknown type {rtype!r}")
    stackable = bool(d.get("stackable", False))
    if stackable and rtype not in PER_UNIT:
        raise RuleError(f"rule {rid}: only percent_off/amount_off can be stackable")
    common = dict(
        id=rid,
        promo_id=d.get("promo_id") or rid,
        type=rtype,
        priority=_int(d, "priority", rid, minimum=-(10**6), required=False) or 0,
        group=d.get("group"),
        stackable=stackable,
        nth_visit=_int(d, "nth_visit", rid, minimum=1, required=False),
        limit_days=_int(d, "limit_days", rid, minimum=1, required=False),
    )
    if rtype == "percent_off":
        bp = _int(d, "value_bp", rid, minimum=1)
        if bp > 10000:  # type: ignore[operator]
            raise RuleError(f"rule {rid}: value_bp must be <= 10000")
        return Rule(**common, target=_target(d.get("target"), rid), value_bp=bp)
    if rtype == "amount_off":
        return Rule(**common, target=_target(d.get("target"), rid), amount=_int(d, "amount", rid, minimum=1))
    if rtype == "buy_x_get_y":
        return Rule(**common, buy=_slot(d.get("buy"), rid), get=_slot(d.get("get"), rid))
    if rtype == "bundle_price":
        items = d.get("items")
        if not isinstance(items, list) or not items:
            raise RuleError(f"rule {rid}: bundle needs a non-empty 'items' list")
        return Rule(**common, items=tuple(_slot(i, rid) for i in items), price=_int(d, "price", rid, minimum=0))
    # spend_threshold: exactly one of value_bp / amount
    bp = _int(d, "value_bp", rid, minimum=1, required=False)
    amt = _int(d, "amount", rid, minimum=1, required=False)
    if (bp is None) == (amt is None):
        raise RuleError(f"rule {rid}: spend_threshold needs exactly one of value_bp or amount")
    if bp is not None and bp > 10000:
        raise RuleError(f"rule {rid}: value_bp must be <= 10000")
    return Rule(**common, threshold=_int(d, "threshold", rid, minimum=0), value_bp=bp, amount=amt)


@dataclass(frozen=True)
class RuleSet:
    """Immutable compiled rule set for one version."""

    version: int
    rules: tuple[Rule, ...]
    by_sku: dict = field(hash=False)
    by_category: dict = field(hash=False)
    order_rules: tuple[Rule, ...]

    def candidates(self, skus_cats: list[tuple[str, str]]) -> list[Rule]:
        """Only rules relevant to the cart; never scans all rules."""
        seen: dict[str, Rule] = {}
        for sku, cat in skus_cats:
            for r in self.by_sku.get(sku, ()):
                seen[r.id] = r
            for r in self.by_category.get(cat, ()):
                seen[r.id] = r
        for r in self.order_rules:
            seen[r.id] = r
        return sorted(seen.values(), key=lambda r: r.sort_key)


def compile_ruleset(version: int, raw_rules: list[dict]) -> RuleSet:
    if not isinstance(raw_rules, list):
        raise RuleError("rules must be a list")
    rules = [parse_rule(d) for d in raw_rules]
    ids = [r.id for r in rules]
    if len(set(ids)) != len(ids):
        raise RuleError("rule ids must be unique within a version")
    by_sku: dict[str, list[Rule]] = {}
    by_cat: dict[str, list[Rule]] = {}
    order_rules = []
    for r in rules:
        if r.type in ORDER:
            order_rules.append(r)
            continue
        targets = [r.target] if r.type in PER_UNIT else [s.target for s in r.slots()]
        for t in targets:
            bucket = by_sku.setdefault(t.sku, []) if t.sku is not None else by_cat.setdefault(t.category, [])
            if r not in bucket:
                bucket.append(r)
    return RuleSet(
        version=version,
        rules=tuple(sorted(rules, key=lambda r: r.sort_key)),
        by_sku={k: tuple(v) for k, v in by_sku.items()},
        by_category={k: tuple(v) for k, v in by_cat.items()},
        order_rules=tuple(sorted(order_rules, key=lambda r: r.sort_key)),
    )
