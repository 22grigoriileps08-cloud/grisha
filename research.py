"""Сбор данных о вакансиях начинающих IT-специалистов через учебный HH API.

Тема исследования: «Диплом или реальные навыки: что важнее работодателю?»
Сравнение: Москва и Санкт-Петербург, вакансии для кандидатов без опыта
(experience=noExperience) за последние 30 дней.

Требуется Python 3.10+. Сторонние библиотеки НЕ нужны (только стандартная
библиотека). Ключ в файл не вписывается: он вводится при запуске (скрытый ввод)
или берётся из переменной окружения HH_STUDY_TOKEN.

Запуск (Windows):      py -3 research.py
Запуск (Linux/macOS):  python3 research.py

Результат каждого запуска — новая папка results/ГГГГ-ММ-ДД_ЧЧММСС:
  raw.json        все параметры, ответы API и полные карточки выборки;
  vacancies.csv   строки вакансий для Calc (UTF-8, разделитель «;»);
  summary.csv     найденное число (found), загруженные страницы,
                  срезы по уровню образования и параметры выборок;
  requests.log    журнал запросов (метод, путь, параметры, статус, время).
"""

from __future__ import annotations

import csv
import getpass
import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from html import unescape
from re import sub as re_sub
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# --------------------------------------------------------------------------
# 1. ПАРАМЕТРЫ ИССЛЕДОВАНИЯ — меняйте только этот блок
# --------------------------------------------------------------------------

BASE = os.getenv("HH_STUDY_BASE", "https://milushkoff.ru/hh-api").rstrip("/")

# Сравниваемые выборки: город и его ID из справочника /areas
COHORTS = [
    {"label": "Москва", "area": "1"},
    {"label": "Санкт-Петербург", "area": "2"},
]

# Общие условия поиска для всех выборок (одинаковые — это важно для сравнения)
COMMON_PARAMS = {
    "experience": "noExperience",   # кандидаты без опыта работы
    "period": 30,                   # опубликовано за последние 30 дней
    "per_page": 100,                # максимум 100 записей на страницу
}

# Начинающие IT-специалисты: профессиональные роли, названия которых
# содержат одну из подстрок (регистр не важен)
ROLE_PATTERNS = [
    "программист",
    "разработчик",
    "developer",
    "тестировщик",
    "qa",
    "аналитик данных",
    "data scientist",
    "devops",
    "системный администратор",
    "технический писатель",
]

# Срезы по требованию к образованию: параметр education и подпись для отчёта
EDUCATION_SLICES = [
    ("higher", "высшее образование"),
    ("not_required_or_not_specified", "не требуется или не указано"),
    ("special_secondary", "среднее специальное"),
]

MAX_PAGES = 2          # страниц списка на выборку (1 страница = до 100 вакансий)
DETAIL_SAMPLE = 200    # сколько полных карточек скачивать на выборку
PAUSE_SECONDS = 1.3    # пауза между запросами (лимит лаборатории ~1 запрос/с)
MAX_ATTEMPTS = 5

# --------------------------------------------------------------------------
# 2. СЛУЖЕБНЫЙ СЛОЙ: запросы, паузы, повторы
# --------------------------------------------------------------------------

_last_request_time = 0.0
_requests_log: list[dict] = []


def _wait_turn() -> None:
    global _last_request_time
    elapsed = time.monotonic() - _last_request_time
    if elapsed < PAUSE_SECONDS:
        time.sleep(PAUSE_SECONDS - elapsed + random.uniform(0, 0.3))
    _last_request_time = time.monotonic()


def _retry_after_seconds(headers, default: float = 10.0) -> float:
    value = headers.get("Retry-After") if headers else None
    try:
        return min(max(float(value), 1.0), 120.0)
    except (TypeError, ValueError):
        return default


def api_get(path: str, params: dict | None = None, token: str = "") -> tuple[dict, dict]:
    """GET-запрос к учебному API с паузой и ограниченным числом повторов."""
    query = urlencode(params or {}, doseq=True)
    url = BASE + path + (("?" + query) if query else "")
    attempt = 0
    while True:
        attempt += 1
        _wait_turn()
        started = time.monotonic()
        request = Request(url, headers={"Authorization": "Bearer " + token})
        try:
            with urlopen(request, timeout=40) as response:
                payload = json.load(response)
                elapsed_ms = int((time.monotonic() - started) * 1000)
                _requests_log.append({
                    "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "path": path, "query": query, "status": response.status,
                    "cache": response.headers.get("X-Cache"),
                    "request_id": response.headers.get("X-Request-ID"),
                    "ms": elapsed_ms,
                })
                print(f"  HTTP {response.status}  {path}  {elapsed_ms} мс")
                return payload, dict(response.headers)
        except HTTPError as error:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            body = ""
            try:
                body = error.read().decode("utf-8", "replace")[:500]
            except Exception:  # noqa: BLE001
                pass
            _requests_log.append({
                "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "path": path, "query": query, "status": error.code,
                "cache": error.headers.get("X-Cache") if error.headers else None,
                "request_id": error.headers.get("X-Request-ID") if error.headers else None,
                "ms": elapsed_ms, "error": body,
            })
            if error.code in (429, 502, 504) and attempt < MAX_ATTEMPTS:
                wait = _retry_after_seconds(error.headers) if error.code == 429 else 2 ** attempt
                print(f"  HTTP {error.code}: пауза {wait:.0f} с, попытка {attempt + 1}/{MAX_ATTEMPTS}")
                time.sleep(wait + random.uniform(0, 1.0))
                continue
            raise SystemExit(_explain_http_error(error.code, body))
        except (URLError, TimeoutError) as error:
            if attempt < MAX_ATTEMPTS:
                wait = 2 ** attempt
                print(f"  Сеть: {error}. Пауза {wait} с, попытка {attempt + 1}/{MAX_ATTEMPTS}")
                time.sleep(wait)
                continue
            raise SystemExit("Нет соединения с учебным API. Проверьте интернет и повторите позже.")


def _explain_http_error(code: int, body: str) -> str:
    hints = {
        400: "Проверьте параметры запроса по справочнику учебного API.",
        401: "Ключ неверный или отозван: проверьте полный ключ и пробел после Bearer.",
        403: "Возможно, требуется капча: сообщите преподавателю.",
        404: "Путь или ID не найдены (путь может не входить в учебный API).",
        405: "Для методов данных используется только GET.",
        429: "Слишком много запросов: увеличьте PAUSE_SECONDS и повторите позже.",
        503: "Сервис не настроен или приостановлен: сообщите преподавателю.",
    }
    return (f"Ошибка HTTP {code}. {hints.get(code, 'См. раздел «Ошибки» инструкции.')}\n"
            f"Ответ сервера: {body}")


# --------------------------------------------------------------------------
# 3. ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# --------------------------------------------------------------------------

def html_to_text(value: str | None) -> str:
    """Убирает HTML-разметку из описания вакансии."""
    if not value:
        return ""
    text = re_sub(r"<br\s*/?>", "\n", value, flags=2)          # 2 == re.IGNORECASE
    text = re_sub(r"</(p|li|ul|ol|div)>", "\n", text, flags=2)
    text = re_sub(r"<[^>]+>", " ", text)
    return re_sub(r"[ \t]+", " ", unescape(text)).strip()


def resolve_it_roles(token: str) -> list[dict]:
    """Возвращает профессиональные роли, относящиеся к IT, по справочнику."""
    catalog, _ = api_get("/professional_roles", token=token)
    roles: list[dict] = []
    if isinstance(catalog.get("categories"), list):
        for category in catalog["categories"]:
            for role in category.get("roles", []):
                roles.append({"id": str(role["id"]), "name": role["name"],
                              "category": category.get("name", "")})
    for role in catalog.get("items", []) if isinstance(catalog.get("items"), list) else []:
        roles.append({"id": str(role["id"]), "name": role["name"],
                      "category": role.get("category", "")})
    selected = [r for r in roles
                if any(p in r["name"].lower() for p in ROLE_PATTERNS)]
    if not selected:
        raise SystemExit("Не удалось определить IT-роли: проверьте ROLE_PATTERNS "
                         "и ответ /professional_roles.")
    return selected


def base_params(role_ids: list[str], area: str) -> dict:
    params = dict(COMMON_PARAMS)
    params["area"] = area
    params["professional_role"] = role_ids
    return params


def search_page(params: dict, page: int, token: str) -> dict:
    request_params = dict(params)
    request_params["page"] = page
    return api_get("/vacancies", request_params, token)[0]


def clean_vacancy(item: dict, cohort: str) -> dict:
    """Оставляет нужные для анализа поля карточки поиска."""
    salary = item.get("salary") or {}
    snippet = item.get("snippet") or {}
    return {
        "cohort": cohort,
        "id": item.get("id"),
        "name": item.get("name"),
        "employer": (item.get("employer") or {}).get("name"),
        "area": (item.get("area") or {}).get("name"),
        "experience": (item.get("experience") or {}).get("id"),
        "published_at": item.get("published_at"),
        "salary_from": salary.get("from"),
        "salary_to": salary.get("to"),
        "salary_currency": salary.get("currency"),
        "salary_gross": salary.get("gross"),
        "salary_period": (salary.get("salary_period") or {}).get("id") if isinstance(salary.get("salary_period"), dict) else None,
        "schedule": (item.get("schedule") or {}).get("id") if isinstance(item.get("schedule"), dict) else None,
        "work_format": [w.get("id") for w in (item.get("work_format") or [])],
        "employment": (item.get("employment") or {}).get("id") if isinstance(item.get("employment"), dict) else None,
        "requirement_snippet": html_to_text(snippet.get("requirement")),
        "responsibility_snippet": html_to_text(snippet.get("responsibility")),
        "alternate_url": item.get("alternate_url"),
    }


def extract_details(vacancy_id: str, token: str) -> dict:
    """Полная карточка вакансии: навыки и очищенное описание."""
    data, _ = api_get(f"/vacancies/{vacancy_id}", token=token)
    salary = data.get("salary") or {}
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "key_skills": [s.get("name") for s in (data.get("key_skills") or [])],
        "description_text": html_to_text(data.get("description")),
        "education": data.get("education"),
        "salary_from": salary.get("from"),
        "salary_to": salary.get("to"),
        "salary_currency": salary.get("currency"),
        "salary_gross": salary.get("gross"),
        "experience": (data.get("experience") or {}).get("id"),
        "professional_roles": [r.get("name") for r in (data.get("professional_roles") or [])],
        "published_at": data.get("published_at"),
    }


# --------------------------------------------------------------------------
# 4. ОСНОВНОЙ СЦЕНАРИЙ
# --------------------------------------------------------------------------

def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    token = (os.getenv("HH_STUDY_TOKEN") or getpass.getpass("Личный API-ключ (ввод скрыт): ")).strip()
    if not token:
        raise SystemExit("Ключ не введён.")
    if BASE.endswith("/hh-api") is False:
        print(f"Внимание: базовый адрес {BASE} — проверьте, что это учебный сервис.")

    started_at = datetime.now(timezone.utc)
    print(f"Базовый адрес: {BASE}")
    print("Шаг 1/4. Справочник профессиональных ролей…")
    roles = resolve_it_roles(token)
    role_ids = [r["id"] for r in roles]
    print("  Отобрано ролей:", len(roles))
    for role in roles:
        print(f"    {role['id']:>4}  {role['name']}")

    result = {
        "study": "Диплом или реальные навыки: требования к образованию и навыкам "
                 "в вакансиях начинающих IT-специалистов",
        "base_url": BASE,
        "started_at": started_at.isoformat(timespec="seconds"),
        "common_params": COMMON_PARAMS,
        "role_patterns": ROLE_PATTERNS,
        "roles": roles,
        "education_slices": [{"id": i, "title": t} for i, t in EDUCATION_SLICES],
        "cohorts": [],
        "requests": _requests_log,
    }

    vacancies_rows: list[dict] = []
    summary_rows: list[dict] = []

    for index, cohort in enumerate(COHORTS, start=1):
        label, area = cohort["label"], cohort["area"]
        print(f"\nШаг 2/4. Выборка {index}/{len(COHORTS)}: {label} (area={area})")
        params = base_params(role_ids, area)

        found_total = None
        items: list[dict] = []
        pages_loaded = 0
        for page in range(MAX_PAGES):
            data = search_page(params, page, token)
            found_total = data.get("found", found_total)
            page_items = data.get("items") or []
            items.extend(page_items)
            pages_loaded += 1
            pages_available = data.get("pages", 0)
            print(f"  page={page}: found={found_total}, на странице {len(page_items)}, "
                  f"всего страниц {pages_available}")
            if not page_items or page + 1 >= pages_available:
                break

        # Уникальные вакансии внутри выборки (одна вакансия может попасть на
        # соседние страницы при изменении выдачи во время сбора)
        seen: set[str] = set()
        unique_items = []
        for item in items:
            if item.get("id") not in seen:
                seen.add(item.get("id"))
                unique_items.append(item)
        duplicates_removed = len(items) - len(unique_items)
        print(f"  уникальных карточек: {len(unique_items)} (дубликатов убрано: {duplicates_removed})")

        # Срезы по требованию к образованию — только число найденных
        education_counts = {}
        for education_id, education_title in EDUCATION_SLICES:
            slice_params = dict(params)
            slice_params["education"] = education_id
            slice_params["per_page"] = 1
            data = search_page(slice_params, 0, token)
            education_counts[education_id] = {
                "title": education_title,
                "found": data.get("found", 0),
            }
            print(f"  education={education_id}: found={data.get('found', 0)}")

        # Полные карточки для анализа навыков и текста требований
        sample = unique_items[:DETAIL_SAMPLE]
        print(f"  Шаг 3/4. Полные карточки: {len(sample)}")
        details = []
        for number, item in enumerate(sample, start=1):
            try:
                details.append(extract_details(item["id"], token))
            except SystemExit:
                raise
            except Exception as error:  # noqa: BLE001
                print(f"    карточка {item['id']} не получена: {error}")
            if number % 10 == 0:
                print(f"    {number}/{len(sample)}")

        details_by_id = {d["id"]: d for d in details}
        cohort_vacancies = []
        for item in unique_items:
            row = clean_vacancy(item, label)
            detail = details_by_id.get(item["id"])
            if detail:
                row["key_skills"] = "; ".join(detail["key_skills"])
                row["key_skills_count"] = len(detail["key_skills"])
                row["has_key_skills"] = "да" if detail["key_skills"] else "нет"
                row["description_text"] = detail["description_text"]
                row["in_detail_sample"] = "да"
            else:
                row["key_skills"] = ""
                row["key_skills_count"] = ""
                row["has_key_skills"] = ""
                row["description_text"] = ""
                row["in_detail_sample"] = "нет"
            cohort_vacancies.append(row)
            vacancies_rows.append(row)

        result["cohorts"].append({
            "label": label,
            "area": area,
            "params": params,
            "found": found_total,
            "pages_loaded": pages_loaded,
            "items_count": len(items),
            "unique_count": len(unique_items),
            "duplicates_removed": duplicates_removed,
            "education_counts": education_counts,
            "vacancies": [clean_vacancy(i, label) for i in unique_items],
            "details": details,
        })

        summary_rows.append({
            "выборка": label,
            "area": area,
            "found": found_total,
            "загружено_карточек": len(unique_items),
            "дубликатов_удалено": duplicates_removed,
            "страниц_загружено": pages_loaded,
            "полных_карточек": len(details),
            "найдено_высшее": education_counts["higher"]["found"],
            "найдено_без_требований": education_counts["not_required_or_not_specified"]["found"],
            "найдено_среднее_спец": education_counts["special_secondary"]["found"],
        })

    result["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    result["requests"] = _requests_log

    # Сохранение результатов
    folder = os.path.join("results", started_at.strftime("%Y-%m-%d_%H%M%S"))
    os.makedirs(folder, exist_ok=True)

    with open(os.path.join(folder, "raw.json"), "w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)

    vacancy_fields = [
        "cohort", "id", "name", "employer", "area", "experience", "published_at",
        "salary_from", "salary_to", "salary_currency", "salary_gross", "salary_period",
        "schedule", "employment", "in_detail_sample", "has_key_skills",
        "key_skills_count", "key_skills", "requirement_snippet",
        "responsibility_snippet", "description_text", "alternate_url",
    ]
    with open(os.path.join(folder, "vacancies.csv"), "w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=vacancy_fields, delimiter=";", extrasaction="ignore")
        writer.writeheader()
        for row in vacancies_rows:
            writer.writerow({k: row.get(k) for k in vacancy_fields})

    with open(os.path.join(folder, "summary.csv"), "w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(summary_rows[0].keys()), delimiter=";")
        writer.writeheader()
        writer.writerows(summary_rows)

    with open(os.path.join(folder, "requests.log"), "w", encoding="utf-8") as file:
        for entry in _requests_log:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")

    print("\nШаг 4/4. Готово.")
    print("Папка результатов:", os.path.abspath(folder))
    print(f"Запросов выполнено: {len(_requests_log)}")
    print("Файлы: raw.json, vacancies.csv, summary.csv, requests.log")


if __name__ == "__main__":
    main()
