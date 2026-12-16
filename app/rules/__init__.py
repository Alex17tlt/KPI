import json
from pathlib import Path

from app.engine.schema import Rules

RULES_DIR = Path(__file__).parent


def load_template(name: str) -> Rules:
    """Load a bundled rules template, e.g. 'finance_notion5'."""
    path = RULES_DIR / f"{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"Шаблон правил «{name}» не найден")
    return Rules.model_validate(json.loads(path.read_text(encoding="utf-8")))


# Department types offered by the admin "create department" form.
# `salary_currency`/`salary` are defaults shown in the form; everything else is edited later in the rules editor.
TEMPLATE_TYPES = [
    {"key": "accounting_olesya", "title": "Процент от показателя",
     "description": "Бонус — процент от месячного показателя (например, спенда), без потолка. "
                    "Дополнительные показатели (расходы, выполнение заявок) отслеживаются.",
     "salary": 80000, "salary_currency": "₽"},
    {"key": "fixed_salary", "title": "Только оклад",
     "description": "Фиксированный оклад, бонус по умолчанию 0. Фаундер ставит разовые и стратегические "
                    "задачи, и те из них, что влияют на KPI, добавляют бонус или штраф. Подходит, например, разработке.",
     "salary": 0, "salary_currency": "₽"},
    {"key": "analytics_daily", "title": "Ежедневный отчёт (дни с нарушениями)",
     "description": "Отчёт каждый календарный день до 14:00. Фаундер отмечает полноту и точность за день; "
                    "бонус снижается по числу дней с нарушениями (0 — 100%, 1 — 75%, 2 — 50%, 3 — 25%, 4+ — 0%).",
     "salary": 1500, "salary_currency": "$"},
    {"key": "finance_notion5", "title": "Задачи и блоки (копия «Финансов»)",
     "description": "Копия задач и блоков отдела «Финансы»: ежедневные и периодические задачи со сроками. "
                    "Суммы и сроки можно менять, состав задач — нет.",
     "salary": 2500, "salary_currency": "$"},
]
SALARY_CURRENCIES = ("₽", "$")


def build_rules(type_key: str, title: str, salary: float, salary_currency: str) -> Rules:
    """Rules for a new department: a bundled template with the chosen title and salary."""
    if type_key not in {t["key"] for t in TEMPLATE_TYPES}:
        raise ValueError("Неизвестный тип отдела")
    if salary_currency not in SALARY_CURRENCIES:
        raise ValueError("Валюта оклада: ₽ или $")
    data = load_template(type_key).model_dump(mode="json")
    data["title"], data["fixed"] = title, salary
    if data["blocks"]:                      # bonus currency stays; salary may be in another one
        data["fixed_currency"] = "" if salary_currency == data["currency"] else salary_currency
    else:                                   # no bonus: a single currency
        data["currency"], data["fixed_currency"] = salary_currency, ""
    return Rules.model_validate(data)
