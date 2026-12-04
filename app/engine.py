"""Pricing engine: a pure function from (rule set, cart, customer context) to a priced quote.

No I/O, no clock and no randomness, and every iteration order is canonical, so the same
input gives byte-identical output on any machine. The search budget is counted in nodes,
not milliseconds, for exactly that reason; a time limit would make a truncated result
depend on CPU speed and load.

Algorithm (DESIGN §4):
  1. index -> candidate rules; reject those whose conditions fail
  2. exclusivity groups: depth-first branch-and-bound over "one rule per group", with an
     admissible upper bound on savings so only promising selections are searched
  3. per selection, the item search: units of the same (sku, category, price) form a group;
     groups that no combo touches are independent (each unit takes its best per-unit rule,
     then stackables). Groups linked by BXGY/bundle rules form independent components, and
     interchangeable groups inside a component are merged into classes. Each component is
     solved by DP memoised on (combo index, remaining counts per class).
  4. best order-level rule (spend threshold, qualifying on the gross subtotal)
  5. spread combo and order savings by largest remainder; build lines and trace
"""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field

from .money import pct_of, spread
from .rules import COMBO, ORDER, PER_UNIT, Rule, RuleSet

sys.setrecursionlimit(20000)

NODE_BUDGET = 20_000  # calibrated so a worst-case quote stays well inside the p95 budget
GREEDY_CHOICE_CAP = 64
GREEDY_NODES = 2_000


@dataclass(frozen=True)
class CustomerCtx:
    customer_id: str | None = None
    visits_this_month: int = 0  # confirmed orders so far this month
    blocked_promos: frozenset = frozenset()  # promo_ids with a live 30-day claim


@dataclass
class _Group:
    sku: str
    category: str
    price: int
    units: list[str] = field(default_factory=list)


class _OutOfBudget(Exception):
    pass


class _Budget:
    """Search allowance for one quote: NODE_BUDGET deterministic work units.

    Once exhausted, all remaining fallback (greedy) work shares one small GREEDY_NODES pool,
    so the worst case per quote is bounded no matter how many clusters/components remain.
    """

    def __init__(self):
        self.nodes = 0
        self.exhausted = False
        self.greedy_mode = False
        self.greedy_left = GREEDY_NODES

    def tick(self, n: int = 1) -> None:
        if self.greedy_mode:
            self.greedy_left -= n
            if self.greedy_left < 0:
                raise _OutOfBudget
            return
        self.nodes += n
        if self.exhausted:
            raise _OutOfBudget
        if self.nodes > NODE_BUDGET:
            self.exhausted = True
            raise _OutOfBudget


# ---- input -----------------------------------------------------------------------------

def _validate_lines(lines: list[dict]) -> None:
    if not isinstance(lines, list) or not lines:
        raise ValueError("cart must have at least one line")
    seen = set()
    for ln in lines:
        if not isinstance(ln, dict):
            raise ValueError("each line must be an object")
        lid = ln.get("line_id")
        if not isinstance(lid, str) or not lid or lid in seen:
            raise ValueError("every line needs a unique non-empty string line_id")
        seen.add(lid)
        for k in ("sku", "category"):
            if not isinstance(ln.get(k), str) or not ln[k]:
                raise ValueError(f"line {lid}: '{k}' must be a non-empty string")
        for k, lo in (("unit_price", 0), ("qty", 1)):
            v = ln.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or v < lo:
                raise ValueError(f"line {lid}: '{k}' must be an integer >= {lo}")


def _build_groups(lines: list[dict]) -> list[_Group]:
    groups: dict[tuple, _Group] = {}
    for ln in lines:
        key = (ln["sku"], ln["category"], ln["unit_price"])
        g = groups.setdefault(key, _Group(*key))
        g.units.extend(f"{ln['line_id']}#{k}" for k in range(1, ln["qty"] + 1))
    return [groups[k] for k in sorted(groups)]


def _eligibility(rule: Rule, ctx: CustomerCtx, excluded: dict[str, str]) -> str | None:
    if rule.id in excluded:
        return excluded[rule.id]
    if rule.nth_visit is not None and ctx.visits_this_month + 1 != rule.nth_visit:
        return "condition_not_met:nth_visit"
    if rule.limit_days is not None:
        if ctx.customer_id is None:
            return "customer_required"
        if rule.promo_id in ctx.blocked_promos:
            return "customer_limit_used"
    return None


def _unit_saving(rule: Rule, price: int) -> int:
    return pct_of(price, rule.value_bp) if rule.type == "percent_off" else min(rule.amount, price)


def _compositions(eligible: list[int], qty: int, avail: list[int]):
    """All ways to take `qty` units from the eligible positions (canonical order)."""
    if qty == 0:
        yield ()
        return
    if not eligible or sum(avail[p] for p in eligible) < qty:
        return
    head, rest = eligible[0], eligible[1:]
    for n in range(min(qty, avail[head]), -1, -1):
        avail[head] -= n
        for tail in _compositions(rest, qty - n, avail):
            yield (((head, n),) if n else ()) + tail
        avail[head] += n


# ---- per-quote tables -----------------------------------------------------------------------

class _Tables:
    """Everything about the cart that does not depend on the exclusivity selection."""

    def __init__(self, groups: list[_Group], eligible: list[Rule]):
        self.groups = groups
        self.gross = sum(len(g.units) * g.price for g in groups)
        self.ns: list[list[tuple[int, Rule]]] = []      # per group: (saving, rule), best first
        self.stack: list[list[Rule]] = []               # per group: stackable rules, canonical
        for g in groups:
            opts = [(_unit_saving(r, g.price), r) for r in eligible
                    if r.type in PER_UNIT and not r.stackable and r.target.matches(g.sku, g.category)]
            self.ns.append(sorted([o for o in opts if o[0] > 0], key=lambda o: (-o[0], o[1].sort_key)))
            self.stack.append([r for r in eligible if r.type in PER_UNIT and r.stackable
                               and r.target.matches(g.sku, g.category)])
        # combos: eligible groups per slot, and an admissible per-unit share of the max saving
        self.components: dict = {}  # per-quote cache of solved combo components
        self.slot_groups: dict[str, list[list[int]]] = {}
        self.slot_sets: dict[str, list[set[int]]] = {}
        self.combo_share: dict[str, float] = {}
        for r in eligible:
            if r.type not in COMBO:
                continue
            sg = [[gi for gi, g in enumerate(groups) if s.target.matches(g.sku, g.category)] for s in r.slots()]
            self.slot_groups[r.id] = sg
            self.slot_sets[r.id] = [set(gl) for gl in sg]
            if r.type == "buy_x_get_y":
                k = r.buy.qty + r.get.qty
                smax = r.get.qty * max((groups[gi].price for gi in sg[1]), default=0)
            else:
                k = sum(s.qty for s in r.items)
                smax = sum(s.qty * max((groups[gi].price for gi in gl), default=0) for s, gl in zip(r.items, sg)) - r.price
            self.combo_share[r.id] = max(smax, 0) / k

    def leaf(self, gi: int, active: set[str]):
        """Final per-unit plan for a unit not used by a combo: best non-stackable, then stackables."""
        price = self.groups[gi].price
        steps = []
        for s, r in self.ns[gi]:
            if r.id in active:
                steps.append((r, s))
                price -= s
                break
        for r in self.stack[gi]:
            if r.id in active and price:
                s = _unit_saving(r, price)
                if s:
                    steps.append((r, s))
                    price -= s
        return self.groups[gi].price - price, steps

    def upper_bound(self, active: set[str], rules: list[Rule], gis: list[int]) -> int:
        """Admissible upper bound on item savings over groups `gis` for an active rule set.

        Every combo application's units together save at most its max saving, so crediting
        each unit max(leaf, max share of any active combo touching it) never underestimates.
        """
        share = [0.0] * len(self.groups)
        for r in rules:
            if r.id in active and r.type in COMBO:
                for gl in self.slot_groups[r.id]:
                    for gi in gl:
                        share[gi] = max(share[gi], self.combo_share[r.id])
        item = 0.0
        for gi in gis:
            item += len(self.groups[gi].units) * max(self.leaf(gi, active)[0], share[gi])
        return math.ceil(item - 1e-9)


# ---- item search for one selection -------------------------------------------------------------

class _Component:
    """Groups linked by combo rules, merged into classes of interchangeable groups."""

    def __init__(self, tables: _Tables, gis: list[int], combos: list[Rule], leaf: list[int], budget: _Budget):
        self.t, self.combos, self.budget = tables, combos, budget
        sig = {gi: (tables.groups[gi].price, leaf[gi],
                    tuple((ci, si) for ci, r in enumerate(combos) for si, gl in enumerate(tables.slot_sets[r.id]) if gi in gl))
               for gi in gis}
        classes: dict[tuple, list[int]] = {}
        for gi in gis:
            classes.setdefault(sig[gi], []).append(gi)
        self.keys = sorted(classes)
        self.members = [classes[k] for k in self.keys]
        self.price = [k[0] for k in self.keys]
        self.leafv = [k[1] for k in self.keys]
        self.start = tuple(sum(len(tables.groups[gi].units) for gi in m) for m in self.members)
        self.slot_pos = [[[pos for pos, k in enumerate(self.keys) if (ci, si) in k[2]]
                          for si in range(len(tables.slot_groups[r.id]))] for ci, r in enumerate(combos)]
        self.memo: dict = {}
        self.result = None  # (saving, apps, leftover, truncated), filled once per quote

    def choices(self, ci: int, counts: tuple, cap: int | None = None):
        """Feasible single applications of combo ci: (used counts per class, saving)."""
        r = self.combos[ci]
        avail = list(counts)
        qtys = [r.buy.qty, r.get.qty] if r.type == "buy_x_get_y" else [s.qty for s in r.items]
        n = 0
        for parts in self._slot_product(self.slot_pos[ci], qtys, avail, 0):
            self.budget.tick()
            if r.type == "buy_x_get_y":
                buy, get = parts
                if max(self.price[p] for p, _ in get) > min(self.price[p] for p, _ in buy):
                    continue  # the free units must be the cheapest of the application
                saving = sum(self.price[p] * k for p, k in get)
            else:
                saving = sum(self.price[p] * k for comp in parts for p, k in comp) - r.price
            if saving <= 0:
                continue
            used = [0] * len(counts)
            for comp in parts:
                for p, k in comp:
                    used[p] += k
            yield tuple(used), saving
            n += 1
            if cap is not None and n >= cap:
                return

    def _slot_product(self, slot_positions, qtys, avail, i):
        if i == len(qtys):
            yield ()
            return
        for comp in list(_compositions(slot_positions[i], qtys[i], avail)):
            for p, k in comp:
                avail[p] -= k
            for rest in self._slot_product(slot_positions, qtys, avail, i + 1):
                yield (comp,) + rest
            for p, k in comp:
                avail[p] += k

    def _leaf_total(self, counts: tuple) -> int:
        return sum(n * v for n, v in zip(counts, self.leafv))

    def _best(self, ci: int, counts: tuple) -> int:
        hit = self.memo.get((ci, counts))
        if hit is not None:
            return hit[0]
        self.budget.tick()
        if ci == len(self.combos):
            val, act = self._leaf_total(counts), None
        else:
            val, act = None, None
            for used, saving in self.choices(ci, counts):  # applying first: ties prefer applying
                v = saving + self._best(ci, tuple(c - u for c, u in zip(counts, used)))
                if val is None or v > val:
                    val, act = v, used
            v = self._best(ci + 1, counts)
            if val is None or v > val:
                val, act = v, None
        self.memo[(ci, counts)] = (val, act)
        return val

    def solve(self):
        """Exact DP. Returns (saving, [(combo, used, saving)], leftover counts)."""
        self._best(0, self.start)
        apps, ci, counts = [], 0, self.start
        while ci < len(self.combos):
            act = self.memo[(ci, counts)][1]
            if act is None:
                ci += 1
                continue
            saving = next(s for u, s in self.choices(ci, counts) if u == act)
            apps.append((self.combos[ci], act, saving))
            counts = tuple(c - u for c, u in zip(counts, act))
        return sum(s for _, _, s in apps) + self._leaf_total(counts), apps, counts

    def greedy(self):
        """Budget fallback: repeatedly take the best positive-gain application from a capped choice list."""
        self.budget.greedy_mode = True
        apps, counts = [], self.start
        try:
            while True:
                best = None
                for ci in range(len(self.combos)):
                    for used, saving in self.choices(ci, counts, cap=GREEDY_CHOICE_CAP):
                        gain = saving - self._leaf_total(used)
                        if gain > 0 and (best is None or gain > best[0]):
                            best = (gain, ci, used, saving)
                if best is None:
                    break
                _, ci, used, saving = best
                apps.append((self.combos[ci], used, saving))
                counts = tuple(c - u for c, u in zip(counts, used))
        except _OutOfBudget:
            pass  # whatever greedy applied so far is valid
        finally:
            self.budget.greedy_mode = False
        return sum(s for _, _, s in apps) + self._leaf_total(counts), apps, counts


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def link(self, items) -> None:
        items = list(items)
        for a, b in zip(items, items[1:]):
            self.parent[self.find(a)] = self.find(b)


class _ItemSearch:
    """Item search for one active rule set over a subset `gis` of the cart's groups."""

    def __init__(self, tables: _Tables, active: set[str], rules: list[Rule], budget: _Budget, gis: list[int]):
        self.plans = {gi: tables.leaf(gi, active) for gi in gis}
        leaf = {gi: p[0] for gi, p in self.plans.items()}
        combos = [r for r in rules if r.id in active and r.type in COMBO]
        uf = _UnionFind(len(tables.groups))
        touched = set()
        for r in combos:
            gl = sorted({gi for sl in tables.slot_groups[r.id] for gi in sl})
            touched.update(gl)
            uf.link(gl)
        comp_groups: dict[int, list[int]] = {}
        for gi in sorted(touched):
            comp_groups.setdefault(uf.find(gi), []).append(gi)
        self.components = []
        for comp_gis in sorted(comp_groups.values()):
            cs = [r for r in combos if any(gi in comp_gis for sl in tables.slot_groups[r.id] for gi in sl)]
            # A component's answer depends only on its groups, its combos and its units' leaf
            # values, so identical components across exclusivity choices are solved once per quote.
            key = (tuple(comp_gis), tuple(r.id for r in cs), tuple(leaf[gi] for gi in comp_gis))
            comp = tables.components.get(key)
            if comp is None:
                comp = tables.components[key] = _Component(tables, comp_gis, cs, leaf, budget)
            self.components.append(comp)
        self.const = sum(len(tables.groups[gi].units) * leaf[gi] for gi in gis if gi not in touched)
        self.budget = budget
        self.truncated = False

    def solve(self):
        total, apps = self.const, []
        for comp in self.components:
            if comp.result is None:
                try:
                    if self.budget.exhausted:
                        raise _OutOfBudget
                    comp.result = comp.solve() + (False,)
                except _OutOfBudget:
                    comp.result = comp.greedy() + (True,)
            s, a, _, truncated = comp.result
            self.truncated |= truncated
            total += s
            apps.extend((comp, r, used, saving) for r, used, saving in a)
        return total, apps


# ---- entry point -----------------------------------------------------------------------------

def price_cart(ruleset: RuleSet, lines: list[dict], ctx: CustomerCtx = CustomerCtx(),
               excluded: dict[str, str] | None = None) -> dict:
    _validate_lines(lines)
    excluded = excluded or {}
    groups = _build_groups(lines)

    rejected: dict[str, str] = {}
    eligible = []
    for r in ruleset.candidates([(g.sku, g.category) for g in groups]):
        reason = _eligibility(r, ctx, excluded)
        if reason:
            rejected[r.id] = reason
        else:
            eligible.append(r)
    tables = _Tables(groups, eligible)
    gross = tables.gross
    budget = _Budget()

    touch = {r.id: _touched_groups(r, tables) for r in eligible}
    by_group: dict[str, list[Rule]] = {}
    for r in eligible:
        if r.group is not None:
            by_group.setdefault(r.group, []).append(r)
    # exclusivity groups containing an order-level rule couple the whole cart: enumerate them outside
    outer_names = sorted(n for n, rs in by_group.items() if any(r.type in ORDER for r in rs))
    inner_names = sorted(n for n in by_group if n not in outer_names)

    # clusters: parts of the cart linked by a combo or by an exclusivity group are solved together;
    # different clusters share no decision, so their best answers simply add up
    uf = _UnionFind(len(groups))
    for r in eligible:
        if r.type in COMBO:
            uf.link(sorted(touch[r.id]))
    for n in by_group:
        uf.link(sorted({gi for r in by_group[n] for gi in touch[r.id]}))
    members: dict[int, list[int]] = {}
    for gi in range(len(groups)):
        members.setdefault(uf.find(gi), []).append(gi)
    clusters = []
    for gis in sorted(members.values()):
        gset = set(gis)
        rules = [r for r in eligible if r.type not in ORDER and touch[r.id] & gset]
        names = [n for n in inner_names if any(touch[r.id] & gset for r in by_group[n])]
        clusters.append((gis, gset, rules, names))

    free_ids = {r.id for r in eligible if r.group is None}
    # an exclusivity group holding order-level rules: at top level decide only WHICH order rule it
    # contributes, or None = "item mode", in which case its item rules join the cluster search
    outer = [[r for r in by_group[n] if r.type in ORDER] + [None] for n in outer_names]
    item_rules = {n: [r for r in by_group[n] if r.type not in ORDER] for n in by_group}
    truncated = False
    cache: dict = {}
    best = None
    for outer_idx, outer_choice in enumerate(_product(outer)):
        try:
            budget.tick(len(clusters))
        except _OutOfBudget:
            truncated = True
            if best is not None:
                break
        item_mode = {n for n, c in zip(outer_names, outer_choice) if c is None}
        results = []
        for ci, (gis, gset, rules, names) in enumerate(clusters):
            mode_names = tuple(n for n in outer_names if n in item_mode and item_rules[n]
                               and any(touch[r.id] & gset for r in item_rules[n]))
            key = (ci, mode_names)
            if key not in cache:
                opts = [item_rules[n] for n in sorted(names + list(mode_names))]
                cache[key] = _solve_cluster(tables, gis, rules, opts, free_ids, budget)
            results.append(cache[key])
        item_saving = sum(res["saving"] for res in results)
        truncated |= any(res["truncated"] for res in results)
        chosen_orders = {c.id for c in outer_choice if c is not None}
        order_rule, order_d = _best_order(eligible, free_ids | chosen_orders, gross, gross - item_saving)
        total = gross - item_saving - order_d
        if best is None or (total, outer_idx) < (best["total"], best["idx"]):
            best = {"total": total, "idx": outer_idx, "order": (order_rule, order_d),
                    "chosen": tuple(c for c in outer_choice if c is not None)
                              + tuple(r for res in results for r in res["chosen"]),
                    "plans": {gi: p for res in results for gi, p in res["search"].plans.items()},
                    "apps": [a for res in results for a in res["apps"]]}

    return _assemble(lines, tables, eligible, best, rejected, budget, truncated, ruleset.version)


def _product(options: list[list[Rule]]):
    """Canonical cartesian product (one rule per exclusivity group); () when there are none."""
    if not options:
        yield ()
        return
    head, rest = options[0], options[1:]
    for r in head:
        for tail in _product(rest):
            yield (r,) + tail


def _touched_groups(r: Rule, tables: _Tables) -> set[int]:
    if r.type in PER_UNIT:
        return {gi for gi, g in enumerate(tables.groups) if r.target.matches(g.sku, g.category)}
    if r.type in COMBO:
        return {gi for sl in tables.slot_groups[r.id] for gi in sl}
    return set()


def _solve_cluster(tables: _Tables, gis: list[int], rules: list[Rule], options: list[list[Rule]],
                   base_active: set[str], budget: _Budget) -> dict:
    """Best item saving for one cluster: depth-first branch-and-bound over its exclusivity choices.

    Children are visited best-bound first; a subtree is cut when its admissible upper bound
    cannot beat the incumbent (or can only tie it with a later canonical index).
    """
    radix = [math.prod(len(o) for o in options[i + 1:]) for i in range(len(options))]
    state = {"best": None, "truncated": False}

    def evaluate(chosen: tuple, idx: int, forced: bool = False):
        if not forced:
            budget.tick(len(gis))
        active = base_active | {r.id for r in chosen}
        search = _ItemSearch(tables, active, rules, budget, gis)
        saving, apps = search.solve()
        state["truncated"] |= search.truncated
        b = state["best"]
        if b is None or (-saving, idx) < (-b["saving"], b["idx"]):
            state["best"] = {"saving": saving, "idx": idx, "chosen": chosen, "search": search, "apps": apps}

    def dfs(level: int, chosen: tuple, idx: int):
        if level == len(options):
            evaluate(chosen, idx)
            return
        later = {x.id for o in options[level + 1:] for x in o}
        kids = []
        for i, r in enumerate(options[level]):
            budget.tick(len(gis) + len(rules))  # a bound costs O(groups + rules)
            active = base_active | {x.id for x in chosen} | {r.id} | later
            kids.append((tables.upper_bound(active, rules, gis), idx + i * radix[level], r))
        for upper, kid_idx, r in sorted(kids, key=lambda k: (-k[0], k[1])):
            b = state["best"]
            if b is not None and (upper < b["saving"] or (upper == b["saving"] and kid_idx > b["idx"])):
                break
            dfs(level + 1, chosen + (r,), kid_idx)

    try:
        dfs(0, (), 0)
    except _OutOfBudget:
        state["truncated"] = True
    if state["best"] is None:  # budget ran out before any full selection: canonical first choices
        state["truncated"] = True
        evaluate(tuple(o[0] for o in options), 0, forced=True)
    out = state["best"]
    out["truncated"] = state["truncated"]
    return out


def _best_order(eligible, active, gross: int, net: int):
    best_rule, best_d = None, 0
    for r in eligible:  # canonical order: ties keep the higher priority / lower id
        if r.type in ORDER and r.id in active and gross >= r.threshold:
            d = pct_of(net, r.value_bp) if r.value_bp else min(r.amount, net)
            if d > best_d:
                best_rule, best_d = r, d
    return best_rule, best_d


def _assemble(lines, tables: _Tables, eligible, best, rejected, budget, truncated, version) -> dict:
    groups = tables.groups
    unit_disc: dict[str, int] = {}
    applied: dict[str, dict] = {}

    def credit(rule: Rule, units: list[str], saving: int):
        a = applied.setdefault(rule.id, {"rule": rule.id, "promo_id": rule.promo_id, "type": rule.type,
                                         "units": [], "saving": 0, "applications": 0})
        a["units"].extend(units)
        a["saving"] += saving
        a["applications"] += 1

    pools = {gi: list(g.units) for gi, g in enumerate(groups)}
    for comp, rule, used, saving in best["apps"]:
        units, prices = [], []
        for cls, n in enumerate(used):
            for _ in range(n):
                gi = next(m for m in comp.members[cls] if pools[m])  # lowest-index units first
                units.append(pools[gi].pop(0))
                prices.append(groups[gi].price)
        for u, d in zip(units, spread(saving, prices)):
            unit_disc[u] = d
        credit(rule, units, saving)

    for gi in range(len(groups)):
        saving, steps = best["plans"][gi]
        for u in pools[gi]:
            unit_disc[u] = saving
            for rule, s in steps:
                credit(rule, [u], s)

    out_lines = []
    for ln in lines:
        units = [f"{ln['line_id']}#{k}" for k in range(1, ln["qty"] + 1)]
        out_lines.append({"line_id": ln["line_id"], "sku": ln["sku"], "qty": ln["qty"],
                          "unit_price": ln["unit_price"], "gross": ln["unit_price"] * ln["qty"],
                          "item_discount": sum(unit_disc.get(u, 0) for u in units),
                          "unit_discounts": [unit_disc.get(u, 0) for u in units]})
    order_rule, order_d = best["order"]
    for l, d in zip(out_lines, spread(order_d, [l["gross"] - l["item_discount"] for l in out_lines])):
        l["order_discount"] = d
        l["net"] = l["gross"] - l["item_discount"] - d
    if order_rule is not None and order_d > 0:
        credit(order_rule, [], order_d)

    chosen_by_group = {r.group: r.id for r in best["chosen"]}
    full = {gi: len(g.units) for gi, g in enumerate(groups)}
    for r in eligible:
        if r.id in applied:
            continue
        if r.group is not None and chosen_by_group.get(r.group, r.id) != r.id:
            rejected[r.id] = f"exclusive_with:{chosen_by_group[r.group]}"
        elif r.type in ORDER:
            rejected[r.id] = "below_threshold" if tables.gross < r.threshold else "worse_total"
        elif r.type in COMBO and not _combo_feasible(r, tables, full):
            rejected[r.id] = "not_applicable"
        else:
            rejected[r.id] = "worse_total"

    rank = {r.id: r.sort_key for r in eligible}
    total = best["total"]
    item_discount = sum(l["item_discount"] for l in out_lines)
    assert sum(l["net"] for l in out_lines) == total, "line nets must sum to the total"
    assert item_discount + order_d == tables.gross - total, "discounts must reconcile"
    return {
        "version": version,
        "subtotal": tables.gross,
        "item_discount": item_discount,
        "order_discount": order_d,
        "total": total,
        "lines": out_lines,
        "trace": {
            "version": version,
            "applied": sorted(applied.values(), key=lambda a: rank[a["rule"]]),
            "rejected": [{"rule": rid, "reason": rejected[rid]} for rid in sorted(rejected)],
            "search": {"nodes": budget.nodes, "truncated": truncated},
        },
    }


def _combo_feasible(r: Rule, tables: _Tables, counts: dict[int, int]) -> bool:
    """Could the full cart form at least one application of r? (used for the trace reason only)"""
    groups, sg = tables.groups, tables.slot_groups[r.id]
    if r.type == "bundle_price":
        need = sum(s.qty * max((groups[gi].price for gi in gl), default=0) for s, gl in zip(r.items, sg))
        return all(sum(counts[gi] for gi in gl) >= s.qty for s, gl in zip(r.items, sg)) and need > r.price
    return sum(counts[gi] for gi in sg[0]) >= r.buy.qty and sum(counts[gi] for gi in sg[1]) >= r.get.qty
