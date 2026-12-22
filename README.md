<div align="center">

# W1bbex FPC Plugins

**Экосистема модульных плагинов и единый менеджер обновлений для FunPay Cardinal**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Tests Hub](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/fpc-plugins-w1bbex-hub.json&label=hub%20tests&style=for-the-badge)](https://github.com/W1bbex/fpc-plugins/actions/workflows/tests.yml)
[![Tests AutoSMM](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/W1bbex/459f378489d53b17ac5961f94e7a5184/raw/fpc-plugins-autosmm.json&label=autosmm%20tests&style=for-the-badge)](https://github.com/W1bbex/fpc-plugins/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](./LICENSE)

</div>

> **Открытый репозиторий исходников и готовых однофайловых сборок плагинов от `@W1bbex`: установка и обновление из Telegram через W1bbex Hub без ручной возни с файлами.**

---

## Состав репозитория

| Плагин | Версия | Команды | Доступ | Назначение |
| :--- | :---: | :--- | :---: | :--- |
| **[W1bbex Hub](./plugins/w1bbex-hub/README.md)** | `0.6.1` | `/hub` | Бесплатный | Менеджер каталога, лицензий, установки и автообновления плагинов |
| **[AutoSMM](./plugins/autosmm/README.md)** | `1.1.1` | `/autosmm`, `/chatid`, `/autosmm_debug` | Бесплатный | Автоматическая обработка и трекинг SMM-заказов через PerfectPanel / Peakerr / SocPanel / Vingboost API |

---

## Быстрый старт (через W1bbex Hub)

Рекомендуемый способ — установить один раз **[`W1bbexHub.py`](./W1bbexHub.py?raw=1)** и управлять остальными плагинами прямо из Telegram:

1. Скачайте установочный файл [**W1bbexHub.py**](./W1bbexHub.py?raw=1) из корня репозитория.
2. Поместите `W1bbexHub.py` в папку `plugins/` вашего FunPay Cardinal.
3. Перезапустите Cardinal (`/restart`).
4. Отправьте `/hub` в управляющем Telegram-боте и нажмите **«Каталог плагинов»**.
5. Выберите нужный плагин (например, **AutoSMM**), нажмите **«Установить»** и выполните `/restart`.

> [!TIP]
> Платные плагины поддерживаются через **«Добавить ключ»** в `/hub`, а бесплатные ставятся в один клик без ключа.

---

## Возможности

### W1bbex Hub (`v0.6.1`)
- **Каталог прямо в Telegram** — установка, переустановка, обновление и удаление плагинов без SSH и FTP.
- **Уведомления об обновлениях Hub и плагинов** — фоновая проверка самого Hub и плагинов каждые 30 минут с переключателем **«Уведомления включены / выключены»**.
- **Безопасная установка** — проверка SHA-256 и синтаксиса `.py`, автоматическая архивация legacy-дублей и генерация loader-файлов.
- **Самообновление Hub** — загрузка новой версии в `W1bbexHub.py` и баннер-подтверждение после перезапуска Cardinal.

### AutoSMM (`v1.1.1`)
- **Привязка лотов FunPay** — гибкий маппинг товаров на услуги подключённых SMM-панелей (PerfectPanel / Peakerr / SocPanel / Vingboost API).
- **Диалог с покупателем** — запрос ссылки или `@username`, валидация ввода, настраиваемые шаблоны сообщений и отмена заказа.
- **Надёжное хранение** — SQLite (`autosmm.db`) и атомарная запись конфигов с резервным копированием и восстановлением из Telegram.
- **Финансы и аналитика** — учёт себестоимости, конвертация валют, проверка балансов панелей и отчёты по заказам.

---

## Архитектура

| Путь | Назначение |
| :--- | :--- |
| `W1bbexHub.py` | Собранный однофайловый бандл W1bbex Hub (`plugins/w1bbex-hub/build.py`) |
| `plugins/w1bbex-hub/hub/` | Исходники W1bbex Hub: `core`, `storage`, `installer*`, `ui/`, `handlers`, `lifecycle` |
| `plugins/autosmm/AutoSMM.py` | Собранный однофайловый бандл AutoSMM (`plugins/autosmm/build.py`) |
| `plugins/autosmm/src/` | Исходники AutoSMM: `core/`, `services/`, `storage/`, `tg/`, `models`, `runtime` |
| `scripts/` | Изолированный раннер тестов и проверка детерминизма бандлов |

---

## Сборка и проверка

Плагины разрабатываются модульно в `hub/` (W1bbex Hub) и `src/` (AutoSMM), а для установки в FunPay Cardinal собираются в независимые однофайловые `.py`-бандлы.

```bash
# Сборка W1bbexHub.py (результат — в корне репозитория)
python plugins/w1bbex-hub/build.py

# Сборка AutoSMM.py (результат — plugins/autosmm/AutoSMM.py)
python plugins/autosmm/build.py

# Проверка линтеров, типов и синхронности бандлов
ruff check --no-cache .
mypy --config-file pyproject.toml plugins/autosmm/src plugins/w1bbex-hub/hub scripts/verify_bundles.py scripts/run_tests.py plugins/autosmm/build.py plugins/w1bbex-hub/build.py
python -u scripts/verify_bundles.py

# Полный изолированный прогон обоих плагинов с проверкой branch-покрытия (>=85% / security >=80%)
python -u scripts/run_tests.py --check-coverage
```

---

## Поддержка и ссылки

- Telegram-канал с обновлениями: [@w1bbexplugins](https://t.me/w1bbexplugins)
- Связь с автором: [@w1bbex](https://t.me/w1bbex)
- GitHub: [W1bbex](https://github.com/W1bbex)

---

## Лицензия

Проект распространяется под лицензией [MIT](./LICENSE).
