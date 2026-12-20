"""Settlement amounts from Flowwow order costDetails, in integer kopecks."""
from decimal import Decimal, InvalidOperation


def amount(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid Flowwow financial amount") from None
    if not number.is_finite() or number < 0:
        raise ValueError("Invalid Flowwow financial amount")
    kopecks = number * 100
    if kopecks != kopecks.to_integral_value():
        raise ValueError("Unexpected precision in Flowwow financial amount")
    return int(kopecks)


def settlement(raw):
    details = raw.get("costDetails")
    fields = ("commissionSum", "clientBonuses", "rentCost", "deliveryCompensationCost")
    if not isinstance(details, dict) or details.get("currency") != "RUB":
        return None
    if any(not isinstance(details.get(key), dict) or "value" not in details[key] for key in fields):
        return None
    income_fields = ("productPrice", "dopProductPrice", "delivery")
    if any(not isinstance(details.get(key), dict) or "value" not in details[key] for key in income_fields):
        return None
    paid = sum(amount(details[key]["value"]) for key in income_fields)
    deductions = {key: amount(details[key]["value"]) for key in fields}
    total = sum(deductions.values())
    if total > paid:
        raise ValueError("Flowwow deductions exceed paid amount")
    return {"paid_kopecks": paid, "deductions_kopecks": total,
            "net_kopecks": paid - total, "deductions": deductions}
