# SVITLO.LIVE Background Monitor

Незалежний монітор аварійних повідомлень для Костополя / Рівненщини.
Працює через GitHub Actions та надсилає сповіщення в ntfy.sh.

## Налаштування

1. У `Settings → Secrets and variables → Actions` створити секрет `NTFY_TOPIC`
   зі значенням назви вашої приватної теми ntfy.
2. Переконатися, що репозиторій має дозвіл `Settings → Actions → General →
   Workflow permissions → Read and write permissions`.
3. Додати файли з цього архіву в корінь репозиторію, зберігши структуру `.github/workflows/`.
4. Відкрити `Actions → SVITLO.LIVE Background Monitor → Run workflow` для першого тестового запуску.
5. Перевірити вкладку Actions та отримання повідомлення в ntfy.

## Важливо

- Розклад — кожні 5 хвилин, але GitHub Actions не гарантує запуск рівно хвилина-в-хвилину.
- Стан дедуплікації зберігається у `state.json` в репозиторії.
- Скрипт ігнорує новини старші за 12 годин; для офіційних новин потрібна дата публікації, яку можна розпізнати.
- Це перша версія монітора. Перевірка HTML-структури сайтів може потребувати адаптації, якщо сайти змінять розмітку.
- Не додавайте назву ntfy topic або токени в код чи README. Зберігайте їх лише в GitHub Secrets.


## SVITLO.LIVE dashboard

A static dashboard is published from the `docs/` directory.

To enable it:
1. Open **Settings → Pages** in this repository.
2. Under **Build and deployment**, choose **Deploy from a branch**.
3. Select branch **main** and folder **/docs**, then Save.
4. After the first successful monitor run, open the Pages URL shown in Settings → Pages.

The monitor writes a public-safe snapshot to `docs/status.json` and commits it together with `state.json`. The dashboard shows the latest published queue 2.1 schedule transitions, source health, and daily counters. It refreshes its data every minute.

The dashboard is informational: it displays the published planned schedule and does not measure actual voltage or confirm a physical power switch.
