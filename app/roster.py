"""Names and confirmed shift dates for REN."""
from datetime import date

# Confirmed marks from «График REN», checked on 16 December 2026. Blank dates have no assignee.
CONFIRMED_SHIFTS = {
    (2026, 12): {
        "Аня": {1, 2, 5, 6, 10, 11, 15, 16, 20, 21, 25, 26, 27, 28},
        "Кристина": {1, 3, 4, 7, 8, 9, 12, 13, 14, 17, 18, 19, 22, 23, 24, 28, 29, 30, 31},
    },
    (2027, 1): {
        "Аня": {3, 4, 5, 6, 8, 9, 11, 12, 15, 16, 17},
        "Кристина": {14, 18},
    },
}
ROSTER_START = date(2026, 12, 1)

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


def confirmed_staff(day: date) -> set[str] | None:
    if day < ROSTER_START:
        return None
    return {name for name, days in CONFIRMED_SHIFTS.get((day.year, day.month), {}).items()
            if day.day in days}
