"""Names and confirmed shift dates for REN."""
from datetime import date

SHIFT_START = date(2026, 12, 15)
KRISTINA_START = date(2026, 12, 17)
REGULAR_CYCLE_START = date(2026, 12, 20)

NAMES = {
    "аня": "Аня", "анна": "Аня",
    "кристина": "Кристина", "катя": "Кристина", "екатерина": "Кристина",
    "арсен": "Арсен",
}


def name_key(name: str) -> str:
    return name.strip().casefold().split(" ", 1)[0]


def studio_team(users: list[dict]) -> list[dict]:
    team = {}
    for user in users:
        key = name_key(user["name"])
        if key == "флорист":
            continue
        name = NAMES.get(key, user["name"])
        previous = team.get(name)
        if previous is None or key == name.casefold():
            team[name] = {**user, "name": name}
    order = {"Арсен": 0, "Аня": 1, "Кристина": 2}
    return sorted(team.values(), key=lambda user: order.get(user["name"], 3))


def scheduled_name(day: date) -> str | None:
    if day < SHIFT_START:
        return None
    if day < KRISTINA_START:
        return "Аня"
    if day < REGULAR_CYCLE_START:
        return "Кристина"
    return "Аня" if (day - REGULAR_CYCLE_START).days % 4 < 2 else "Кристина"
