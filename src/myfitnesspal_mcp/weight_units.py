"""Body-weight units: MyFitnessPal tags every weigh-in with a unit, and the
account's profile says which unit the user works in (unit_preferences.weight).
Values are only ever converted between those two, never assumed."""

KG_PER_UNIT = {"kg": 1.0, "lb": 0.45359237, "st": 6.35029318}

_ALIASES = {
    "kg": "kg",
    "kgs": "kg",
    "kilo": "kg",
    "kilos": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "lb": "lb",
    "lbs": "lb",
    "pound": "lb",
    "pounds": "lb",
    "st": "st",
    "stone": "st",
    "stones": "st",
}


def normalize_weight_unit(unit) -> str | None:
    """'kg', 'lb' or 'st' for any spelling MFP uses; None when absent or
    unrecognised, so callers leave the value untouched rather than guess."""
    if not isinstance(unit, str):
        return None
    return _ALIASES.get(unit.strip().lower())


def profile_weight_unit(profile: dict | None) -> str | None:
    preferences = (profile or {}).get("unit_preferences") or {}
    return normalize_weight_unit(preferences.get("weight"))


def account_weight_unit(client) -> str | None:
    return getattr(client, "weight_unit", None)


def convert_weight(value: float, from_unit: str | None, to_unit: str | None) -> float:
    if from_unit is None or to_unit is None or from_unit == to_unit:
        return float(value)
    return float(value) * KG_PER_UNIT[from_unit] / KG_PER_UNIT[to_unit]
