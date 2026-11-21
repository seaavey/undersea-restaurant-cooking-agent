"""Recipe engine: recipes as configurable operation sequences.

A recipe is *data*, not code. Nothing is invented here: `assets/recipes/`
ships a clearly-marked example file; real recipes must be derived from
recorded gameplay (tools/demonstrate.py) and validated by
`tools/validate_recipes.py` before the scheduler will use them.

Operations are pure descriptions. The ActionExecutor turns them into taps
using calibrated anchor points. Coordinates never appear in a recipe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

VALID_OPS = {
    "move",          # slide the ingredient/shelf carousel: {"target": "<ingredient>"}
    "select",        # tap an ingredient slot:            {"ingredient": "<name>"}
    "assign_station",# tap a station to start cooking:   {"station": "<id>", "item": "<item>"}
    "wait",          # intentionally do nothing for n s: {"seconds": 0.0}
    "collect",       # tap a cooked product:             {"station": "<id>"}
    "assemble",      # drop into the plate:              {"item": "<item>"}
    "serve",         # serve the customer:               {"customer": "<id or any>"}
}

TERMINAL_OPS = {"serve"}
CLICK_OPS = {"move", "select", "assign_station", "collect", "assemble", "serve"}


class RecipeError(ValueError):
    pass


@dataclass
class Step:
    op: str
    params: dict[str, Any] = field(default_factory=dict)
    optional: bool = False
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"op": self.op, **self.params, "optional": self.optional, "note": self.note}

    @classmethod
    def from_dict(cls, data: Any) -> "Step":
        if isinstance(data, str):
            parts = data.split()
            if not parts:
                raise RecipeError("empty step")
            return cls(op=parts[0], params={"target": parts[1]} if len(parts) > 1 else {})
        if isinstance(data, dict):
            payload = dict(data)
            op = payload.pop("op", None) or payload.pop("action", None)
            if not op:
                raise RecipeError(f"step without 'op': {data!r}")
            optional = bool(payload.pop("optional", False))
            note = str(payload.pop("note", ""))
            return cls(op=str(op), params=payload, optional=optional, note=note)
        raise RecipeError(f"invalid step: {data!r}")


@dataclass
class Recipe:
    name: str
    steps: list[Step]
    serves: int = 1
    duration_hint: float = 0.0
    validated: bool = False
    source: str = ""
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def clicks(self) -> int:
        return sum(1 for s in self.steps if s.op in CLICK_OPS)

    @property
    def stations(self) -> set[str]:
        return {str(s.params.get("station")) for s in self.steps
                if s.op == "assign_station" and s.params.get("station")}

    def signature(self) -> str:
        return "|".join(f"{s.op}:{sorted(s.params.items())!r}" for s in self.steps)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "serves": self.serves,
            "duration_hint": self.duration_hint,
            "validated": self.validated,
            "source": self.source,
            "notes": self.notes,
            "steps": [s.as_dict() for s in self.steps],
            **({"extra": self.extra} if self.extra else {}),
        }


def validate_recipe_dict(data: dict[str, Any], name: str | None = None) -> list[str]:
    """Return a list of human readable problems (empty == valid)."""
    problems: list[str] = []
    if not isinstance(data, dict):
        return ["recipe must be a mapping"]
    steps_raw = data.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        problems.append("recipe needs a non-empty 'steps' list")
        return problems
    ops_seen: list[str] = []
    for i, raw in enumerate(steps_raw):
        try:
            step = Step.from_dict(raw)
        except RecipeError as exc:
            problems.append(f"step {i}: {exc}")
            continue
        ops_seen.append(step.op)
        if step.op not in VALID_OPS:
            problems.append(f"step {i}: unknown op '{step.op}' (valid: {sorted(VALID_OPS)})")
        if step.op == "assign_station" and not step.params.get("station"):
            problems.append(f"step {i}: assign_station needs 'station'")
        if step.op == "select" and not step.params.get("ingredient"):
            problems.append(f"step {i}: select needs 'ingredient'")
        if step.op == "wait" and "seconds" not in step.params:
            problems.append(f"step {i}: wait needs 'seconds'")
    serve_idx = [i for i, op in enumerate(ops_seen) if op == "serve"]
    if not serve_idx:
        problems.append("recipe never serves (missing 'serve' step)")
    elif serve_idx[-1] != len(ops_seen) - 1:
        problems.append("'serve' must be the final step")
    if ops_seen.count("assemble") > 1:
        problems.append("multiple 'assemble' steps: plate can only hold one order")
    return problems


def load_recipe(path: str | Path) -> Recipe:
    p = Path(path)
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    name = str(data.pop("name", p.stem))
    problems = validate_recipe_dict(data, name)
    if problems:
        raise RecipeError(f"{p.name}: " + "; ".join(problems))
    return Recipe(
        name=name,
        steps=[Step.from_dict(s) for s in data["steps"]],
        serves=int(data.get("serves", 1)),
        duration_hint=float(data.get("duration_hint", 0.0)),
        validated=bool(data.get("validated", False)),
        source=str(p),
        notes=str(data.get("notes", "")),
        extra={k: v for k, v in data.items()
               if k not in {"name", "steps", "serves", "duration_hint", "validated", "notes"}},
    )


class RecipeBook:
    def __init__(self, directory: str | Path | None = None):
        self.directory = Path(directory) if directory else None
        self.recipes: dict[str, Recipe] = {}
        self.errors: dict[str, str] = {}

    def load(self) -> "RecipeBook":
        self.recipes.clear()
        self.errors.clear()
        if not self.directory or not self.directory.exists():
            return self
        for path in sorted(list(self.directory.rglob("*.yaml")) + list(self.directory.rglob("*.yml"))):
            try:
                recipe = load_recipe(path)
            except Exception as exc:  # noqa: BLE001 - keep going, report later
                self.errors[path.name] = str(exc)
                continue
            self.recipes[recipe.name] = recipe
        return self

    def __len__(self) -> int:
        return len(self.recipes)

    def get(self, name: str | None) -> Recipe | None:
        if not name:
            return None
        if name in self.recipes:
            return self.recipes[name]
        return next((r for n, r in self.recipes.items() if n.lower() == name.lower()), None)

    def usable(self, require_validated: bool = True) -> list[Recipe]:
        return [r for r in self.recipes.values() if r.validated or not require_validated]

    def from_demo(self, actions: list[dict[str, Any]], name: str,
                  items: Iterable[str] | None = None) -> Recipe:
        """Derive a draft recipe from recorded demonstration actions.

        Drafts are never `validated`; they must be replayed and checked first.
        """
        steps: list[Step] = []
        for act in actions:
            kind = act.get("action") or act.get("kind")
            if kind == "tap":
                target = act.get("target") or act.get("element") or {}
                element = str(target.get("element") or target.get("kind") or "unknown")
                label = target.get("label") or target.get("name")
                if element == "ingredient":
                    steps.append(Step("select", {"ingredient": label or "unknown"}))
                elif element == "station":
                    steps.append(Step("assign_station", {"station": label or "unknown"}))
                elif element == "product":
                    steps.append(Step("collect", {"station": act.get("station") or label or "unknown"}))
                elif element == "assembly":
                    steps.append(Step("assemble", {"item": label or "unknown"}))
                elif element == "customer":
                    steps.append(Step("serve", {"customer": label or "any"}))
                else:
                    steps.append(Step("select", {"ingredient": label or element}, optional=True,
                                      note="derived from unlabelled tap"))
            elif kind == "swipe":
                steps.append(Step("move", {"target": act.get("target", "shelf"),
                                           "dx": act.get("dx", 0), "dy": act.get("dy", 0)}))
        if not any(s.op == "serve" for s in steps):
            steps.append(Step("serve", {"customer": "any"}))
        return Recipe(name=name, steps=steps, validated=False, source="demo",
                      notes="draft derived from recorded demonstration; validate before use")


def build_burger_from_demo(**_: Any) -> Recipe:  # pragma: no cover - convenience hook
    raise NotImplementedError("recipes must come from recorded gameplay, not from code")
