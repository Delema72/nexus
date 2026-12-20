NEXUS Messenger — сборка для Render и локального запуска

Состав:
- app.py — Flask + Flask-SocketIO, регистрация, вход, личные сообщения и сигналинг звонков.
- templates/auth.html — единая страница регистрации/входа.
- templates/chat.html — интерфейс чата.
- static/style.css, static/app.js — оформление и клиентская логика.
- render.yaml — настройки деплоя на Render.
- requirements.txt — зависимости.

ДЕПЛОЙ НА RENDER
1. Распакуйте архив на телефоне/компьютере.
2. Загрузите ВСЕ файлы и папки в один GitHub-репозиторий. Не загружайте только app.py:
   папки templates и static обязательны.
3. В Render выберите New + → Blueprint и подключите этот репозиторий
   (либо создайте Web Service вручную).
4. Если создаёте Web Service вручную:
   Build Command: pip install -r requirements.txt
   Start Command: gunicorn --worker-class gthread --workers 1 --threads 100 --bind 0.0.0.0:$PORT app:app
5. После деплоя откройте адрес Render. Проверка сервера: /health должна вернуть {"status":"ok"}.

ЛОКАЛЬНЫЙ ЗАПУСК
python -m pip install -r requirements.txt
python app.py
Откройте http://127.0.0.1:5001

ВАЖНО ПРО ХРАНЕНИЕ
На бесплатном Render файловая система временная. SQLite-файл nexus.db может пропасть
при перезапуске, новом деплое или переносе экземпляра. Для постоянного хранения
нужен подключённый Persistent Disk (платный план) и переменная DATABASE_PATH,
например /var/data/nexus.db, либо перенос базы на PostgreSQL.
С одним процессом приложения работает локальный список присутствия. Поэтому в конфигурации
оставлен один Gunicorn worker.

ЗВОНКИ
Сигналинг WebRTC реализован, но для стабильных звонков между разными сетями нужен
TURN-сервер и HTTPS. Встроенный STUN не гарантирует соединение в сетях с жёстким NAT.
Браузер должен разрешить доступ к микрофону/камере.

БЕЗОПАСНОСТЬ
Render Blueprint автоматически создаёт SECRET_KEY. Не публикуйте его и не вставляйте
пароли/ключи в исходники. Для публичного использования дополнительно нужны защита
от перебора паролей, ограничения частоты событий и резервное копирование базы.


NEXUS CINEMA
- Open /cinema after login.
- Create a room and share the invite link.
- Room owner selects YouTube or VK Video and pastes a supported video link.
- YouTube uses the official YouTube IFrame Player API.
- VK uses the VK embedded video player API where available.
- Room play/pause/seek state is relayed with Socket.IO and stored in SQLite.

BACKGROUND PLAYBACK LIMITATION
The app keeps the room state and re-synchronizes after the browser returns to the foreground.
It requests Screen Wake Lock while the page is visible to prevent the display from sleeping.
iOS Safari and third-party embedded players can suspend playback/audio when the tab is backgrounded
or the screen is locked. A website cannot override YouTube/VK DRM, browser, or operating-system
background playback restrictions. Picture-in-Picture and background audio depend on the source
player, browser, and device policy.
