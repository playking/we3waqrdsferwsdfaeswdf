## Основные функции и возможности

### Работа с Docker

- `docker_dry_run(project, services)`: Выполняет проверку перед запуском (dry-run). Проверяет доступность Docker-демона, версию Docker, свободное место на диске. Анализирует `docker-compose.yml`: находит сервисы и их зависимости (`depends_on`), текущее состояние контейнеров. Возвращает «план» запуска для каждого сервиса — какие контейнеры будут запущены, какие уже запущены, нет ли конфликтов портов, отсутствующих зависимостей и т.д.  
- **API** `/api/docker/dry-run/<project>` (POST): Вызывает `docker_dry_run` и возвращает план запуска в JSON. Ожидает тело запроса вида `{ "services": ["svc1", "svc2", ...] }`.  
- `run_services(project, services, backend='docker', action='up')`: Запускает или останавливает контейнеры из списка сервисов. Для `action='up'` выполняет `docker compose up -d [services]`, для `stop` — `docker compose stop [services]`. Формирует переменные окружения вида `<service>_port` для переопределения портов. Возвращает вывод команды и дополнительные данные.  
- **API** `/api/docker/run/<project>` (POST): Запускает сервисы через Docker. В теле JSON передаётся `"services": [...]`. Производится запись в аудит-лог (функция `write_audit_log`). Возвращает результат запуска.  
- **API** `/api/docker/stop/<project>` (POST): Останавливает сервисы (`docker compose stop`). Аналогично записывает действие в аудит-лог.  
- `docker_service_check(ssh_host, project_dir, service)`: Проверяет статус одного Docker-сервиса. Вызывает `docker compose ps -q`, `docker inspect` и прочие команды через SSH (или локально), чтобы узнать: состояние контейнера (`running`, `exited` и т.д.), статус здоровья, политику рестарта, существует ли контейнер/образ и т.д. Возвращает словарь с информацией о сервисе (`status`, `state`, `health`, `restart_policy`, `container_exists`, `image_exists`, `msg`).  
- `docker_check_services_new(project)`: **API** `/api/docker/check/<project>` (POST). Для каждого сервиса запускает `docker_service_check`, дополнительно выполняет сетевые тесты (TCP/HTTP) согласно конфигу, собирает метрики (`docker_stats_check_ssh`), версию образа (`docker_image_version_check`) и права на тома (`check_volumes_access`). Возвращает сводный отчёт о статусе всех сервисов в проекте.  
- `get_container_names(ssh_host, project_dir, services)`: Возвращает реальные имена запущенных контейнеров для сервисов (по `docker inspect`).  
- `docker_stats_check_ssh(host, project_dir, services)`: Через `docker stats --no-stream` получает загрузку CPU и памяти по каждому контейнеру. Возвращает словарь вида `{ container_name: {cpu: <float>, mem: <float>} }`.  
- `check_volumes_access(project_dir, services)`: Проверяет возможность записи в файловую систему проекта. Для каждого сервиса создаёт и удаляет временный файл в директории проекта. Это позволяет убедиться, что на сервере есть права доступа.  
- **API** `/api/docker/logs/<project>` (GET): Возвращает логи всех контейнеров проекта (`docker compose logs`). Формирует вывод в виде plain text.

### Работа с Ansible

- `ansible_ping(host, user)`: Выполняет команду `ansible all -i <host>, -u <user> -m ping` для проверки доступности хоста по SSH. Возвращает JSON `{ status: True/False, msg: <output> }`.  
- **API** `/api/ansible/ping/<project>` (GET): Проверяет SSH-подключение к хосту проекта через Ansible. Возвращает результат `ansible_ping`.  
- `ansible_run_project_services(project)` (POST): Запускает указанные сервисы для Ansible-проекта. Формирует команду `ansible-playbook -i "<host>," playbook.yml -u <user> --extra-vars "ansible_become_pass=<ssh_pass> ansible_user=<user>" --tags <services> --become -v`. Записывает вывод в лог-файл (`logs/ansible_<client_ip>.log`). Возвращает сообщение об успехе или ошибке.  
- `ansible_stop_project_services(project)` (POST): Аналогично запускает playbook `uninstall.yml` с тегами для остановки/удаления сервисов.  
- `normalize_ansible_tests(test_conf)`: Вспомогательная функция для преобразования настроек тестов Ansible. Принимает словарь конфигурации `test` и возвращает список тестов вида `{type: <test_type>, ...params}`. Позволяет гибко описывать несколько типов тестов в `config.yml`.  
- `ansible_check_services(project)` (POST): Проверяет работоспособность сервисов Ansible-проекта на целевом хосте. По конфигу пробегает по каждому включённому сервису и выполняет тесты:  
  - **systemd**: `systemctl is-active <service>` — активность службы.  
  - **tcp**: `ss -tuln | grep :<port>` — проверка открытого порта.  
  - **port**: `ss -lnt sport = :<port>` — аналогичная проверка порта.  
  - **http**: `curl -s -o /dev/null -w "%{http_code}" http://localhost:<port><path>` — проверка HTTP-ответа (код 200 считается ОК).  
  - **custom**: выполняет произвольную команду (`run_custom_command`) и сравнивает результат с ожидаемым.  
  Функция собирает результаты всех тестов, вычисляет общий статус сервиса (`OK`, `WARN`, `CRIT`) и формирует итоговый отчёт. Также подсчитывает `health_score` — сколько сервисов прошли все проверки.  
- **API** `/api/ansible/check/<project>` (POST): Возвращает JSON со статусом проекта и детальным состоянием сервисов на основе `ansible_check_services`.  
- `ansible_dry_run(project, services)`: Выполняет «сухой» прогон Ansible: вызывает `ansible-playbook --list-tags` и `--syntax-check` для плейбука, затем для каждого тега (сервиса) выполняет `ansible-playbook --check --diff --tags <svc>`. Собирает список задач и информацию о том, какие изменения будут сделаны (без фактического применения). Позволяет увидеть план операций.  
- **API** `/api/ansible/dry-run/<project>` (POST): Возвращает результат `ansible_dry_run` в формате JSON (список задач и ожидаемых изменений).  
- `run_functional_tests(project)` (POST, `/api/tests/run/<project>`): Функция для запуска функциональных тестов доступности сервисов. Читает настройки `test` из `config.yml` и выполняет HTTP или TCP запросы к сервисам, возвращая результаты (статус и время отклика).  
- **API** `/api/ansible/logs/<project>` (GET): Возвращает содержимое последнего лог-файла Ansible для этого клиента (по IP). Обычно это `logs/ansible_<client_ip>.log`.  
- `check_systemd_service(host, service_name)`: Проверяет статус службы через Ansible-модуль `systemd`. **Не используется прямо** в текущей реализации, т.к. проверка делается через `systemctl` вручную.  
- `check_systemd_extended(host, service_name)`: С помощью `systemctl show` собирает подробную информацию о службе (ActiveState, MainPID, Result, и др.). Возвращает эти данные (используется в отчётах детальной проверки).  
- `get_host_resources(host)` и `get_host_resources_extended(host)`: Собирают информацию о ресурсах хоста по SSH: загрузка CPU, память (MB и %), свободное место на диске, swap, средняя загрузка (`load average`), версия ОС. Используются для расширенного отчёта состояния хоста в Ansible-режиме.  
- `run_custom_command(host, cmd)`: Выполняет произвольную команду по SSH, возвращает `stdout`, `stderr`, `returncode`. Используется для проверки пользовательских скриптов (`test: custom`).

### Конфигурация и Git

- `load_config()` / `save_config(cfg)`: Чтение и сохранение основного файла `config.yml`. Практически все API используют эти функции для получения и обновления настроек проектов.  
- **API** `/api/config` (GET): Возвращает весь конфиг `config.yml` в формате JSON.  
- **API** `/api/config` (POST): Принимает новый JSON-конфиг и сохраняет его (перезаписывает `config.yml`).  
- **API** `/api/config/<project_name>` (POST): Обновляет (частичный `merge`) конфигурацию указанного проекта в `config.yml`.  
- `git_clone_or_pull(repo_url)`: Клонирует или обновляет Git-репозиторий в каталог `/tmp`. Используется для интеграции новых проектов.  
- **API** `/api/git/run/` (POST): Ожидает JSON `{ "url": "<git_repo_url>" }`. Выполняет `git clone` или `git pull` репозитория, ищет в нём файл `config.yml` и объединяет найденные настройки с основным `config.yml`. Удобно для добавления нового проекта через веб-интерфейс.


### Мониторинг и события

- `status_checker()`: Фоновый поток, каждые ~1 секунду проверяет статус проектов с `type: docker`, у которых в конфиге включён мониторинг (`monitoring.enabled = true`). Получает список запущенных/остановленных сервисов через `docker compose ps`. Если состояние изменилось, рассылает WebSocket-событие `'status_update'` с данными о запущенных и упавших сервисах.  
- **WebSocket (Socket.IO)** события:  
  - При соединении клиента (`connect`) увеличивается счётчик активных клиентов. При отключении (`disconnect`) — уменьшается.  
  - Клиенты могут отправлять события `tab_active` / `tab_inactive`, чтобы сообщить серверу об активности вкладки. Если все вкладки неактивны, `status_checker` приостанавливает опрос (чтобы не делать лишнюю работу).  
- **API** `/api/monitoring/toggle/<project>` (POST): Включает или выключает мониторинг для проекта. Принимает JSON `{ "enabled": true/false }`. Записывает изменение в `config.yml`.

### Аудит-лог и метрики

- В коде используется модуль `audit` с функцией `write_audit_log`. При старте/остановке сервисов (Docker/Ansible) эта функция записывает информацию о действии в файл аудита (JSON-строки).  
- **API** `/api/audit/logs` (GET): Читает файл аудита и возвращает все записи как JSON-массив. Позволяет просмотреть историю действий (кто что запустил/остановил).  
- **API** `/metrics` (GET): Генерирует статистику в формате Prometheus из аудита. Считает общее число операций, число по проектам/действиям/статусам и т.д. Формирует метрики вида `audit_logs_total`, `audit_logs_status{project="...",action="...",status="..."}`, `audit_logs_services{project="...",service="...",status="..."}`. Это позволяет подключить мониторинг через Prometheus.