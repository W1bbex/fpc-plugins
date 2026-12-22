<div align="center">

# AutoSMM

**Плагин автоматической обработки SMM-заказов для FunPay Cardinal**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/fpc-plugins-autosmm.json&style=for-the-badge)](https://github.com/W1bbex/fpc-plugins/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](./LICENSE)

</div>

> **Полный цикл SMM-заказов: запрос ссылки или `@username`, валидация данных покупателя, отправка в PerfectPanel / Peakerr API, трекинг статуса, возвраты и аналитика прямо в Telegram.**

---

## Основные возможности

- **🔌 Поддержка SMM-панелей** — подключение панелей по API (`PerfectPanel` / `Peakerr`), гибкие API-ключи, проверка баланса и статуса заказов.
- **💬 Диалог с покупателем** — настраиваемые шаблоны ответов, валидация ссылок и `@username`, поддержка отмены и повторного ввода.
- **📦 Лоты и автосинхронизация** — привязка лотов FunPay к сервисам панели, фоновая проверка статусов и автоматический учёт выполнения.
- **💾 Надёжное хранение и бэкапы** — база SQLite (`autosmm.db`), атомарные JSON-конфиги и экспорт/восстановление резервных копий из Telegram.
- **📊 Аналитика и валюты** — расчёт прибыли, конвертация курсов и отчёты по периодам.

Для подключения Vingboost и диагностики ошибок см. [карту интеграции AutoSMM с Vingboost](./vingboost-api.md).

---

## Установка через W1bbex Hub (рекомендуется)

1. Скачайте [W1bbexHub.py](../../W1bbexHub.py?raw=1), поместите в папку `plugins/` FunPay Cardinal и перезапустите Cardinal.
2. В управляющем Telegram-боте отправьте `/hub` и откройте **`🧩 Каталог плагинов`**.
3. Выберите **AutoSMM** и нажмите **«Установить»** (плагин бесплатный, ключ Hub не нужен). При обновлении через Hub старые дубли `AutoSMM` от `@w1bbex` архивируются в `plugins/w1bbex/archive/`.
4. Перезапустите Cardinal (`/restart`). Для управления используйте команду `/autosmm` (доступны также `/chatid` и `/autosmm_debug` для выгрузки лога).

---

## Установка и сборка из исходников

1. Скачайте репозиторий (**Code → Download ZIP**) и распакуйте архив, либо клонируйте его.
2. Откройте терминал в папке `plugins/autosmm`.
3. Соберите однофайловый плагин:
   - Windows / Linux / macOS: `python build.py`
4. Скопируйте полученный `AutoSMM.py` в папку `plugins/` FunPay Cardinal и перезапустите Cardinal (`/restart`).

> [!IMPORTANT]
> Для работы требуются пакеты из [`requirements.txt`](./requirements.txt): `requests>=2.28.0` и `pyTelegramBotAPI>=4.10.0`. Не загружайте одновременно несколько копий `AutoSMM`.

---

## Архитектура

| Слой | Назначение |
| :--- | :--- |
| `src/runtime.py`, `models.py`, `plugin.py` | Пути, метаданные, модели данных, регистрация команд (`/autosmm`, `/chatid`, `/autosmm_debug`) и хуков Cardinal |
| `src/core/` | Логика диалога, матчинг лотов, отправка и поллинг панелей, очередь событий и возвраты |
| `src/services/` | Аналитика, курсы валют, уведомления и телеметрия |
| `src/storage/` | SQLite WAL (`autosmm.db`), атомарные JSON-конфиги, миграции и бэкапы |
| `src/tg/` | Telegram UI и callback-обработчики (`asmm:`) |
| `tests/` | Модульные и интеграционные pytest-тесты |

---

## Сборка и проверка

```bash
# Пересобрать AutoSMM.py
python plugins/autosmm/build.py

# Проверка линтером, типами и branch-покрытием (>=85%) из корня репозитория
ruff check --no-cache .
mypy --config-file pyproject.toml plugins/autosmm/src plugins/autosmm/build.py
python -u scripts/verify_bundles.py
python -u scripts/run_tests.py --plugin autosmm --check-coverage
```

---

## Приватность и телеметрия

- Псевдонимизированный идентификатор `anonymous_install_id` вычисляется как первые 16 hex-символов детерминированного `SHA-256` от строки `autosmm:v1:<username>:<user_id>` (без секретной соли) и передаётся на сервер телеметрии только после явного согласия пользователя (или после завершения ознакомительного периода при включении отправки).

---

## Лицензия

Плагин распространяется под лицензией [MIT](./LICENSE).
