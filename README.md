[Описание функций](https://vgit.mirea.ru/egtarasov/dashboard/-/blob/main/dock_func.md?ref_type=heads)



# USERNAME = "admin"

# PASSWORD = "1234"

## Настройка Ansible-параметров

Перед запуском отредактируйте параметры подключения в начале файла `server.py` под вашу конфигурацию

---

Для корректной работы примеров на основе accel 
```bash
git submodule init

git submodule update --recursive
```
Перед запуском установите зависимости из `requirements.txt`:

```bash
pip install -r requirements.txt
```

Запускаем server.py

```bash
sudo python3 server.py
```

# Файл config.yml

Файл `config.yml` используется для описания проектов и управления сервисами через:

- Docker
- Ansible
- Ansible Pull 

## Общая структура 

```yaml
<project_name>:
  type: <docker | ansible | ansible-pull>
  host: <host>
  path: <path_to_project>
  dependencies:
    <service_name>:
      enabled: <true | false>
      port: <port | default> 
      test:
        <test_type>: <params>
```
## Описание полей 

### project_name

Уникальное время проекта 

```yaml
accel-docker:
```
Произвольное имя, можно называть произвольным именем, используется как наименование проекта 

### type

Тип проекта

- docker - управление через docker-compose
- ansible - управление через ansible-playbook
- ansible-pull

### host

Хост для выполнения команд:

```yaml
host: localhost
host: 192.168.1.12 
```

### path

Путь к проекту:

```yaml
path: /home/user/project
```

- docker - директория с docker-compose.yml
- ansible - директория с playbook.yml

### ssh_pass и ssh_user

Используются для подключения к удалённому хосту при ansible

```yaml
ssh_pass: 123123
ssh_user: egor
```

### dependencies

Список сервисов проекта

```yaml
dependencies:
  nginx:
    enabled: true
```

### enabled

Включает или отключает сервис 

Обычно:

- При написании конфига ставится false
- включается через UI или API

```yaml
enabled: true   # сервис активен
enabled: false  # сервис игнорируется
```

### port

Используется для переопределения порта сервиса

```yaml
port: 3000
port: default
```

Поведение:

- default - используется порт из docker-compose.yml
- число - переопределяет порт через переменные окружения

Важно:

Чтобы это работало, в docker-compose.yml нужно использовать переменные:

```yaml
ports:
  - "${nginx_port}:80"
```

Имя переменной формируется как:

```yaml
<service_name>_port
```

### test

Каждый сервис может иметь набор тестов

### Для Docker 

используются только сетевые проверки

1. HTTP

Проверка доступности веб-сервиса через HTTP запрос.

```yaml
test:
  port: 3000
  type: http
```

Поля:
- port — порт сервиса
- path — URL путь (/ по умолчанию)
- scheme — http или https

2. TCP 

Проверка, что порт открыт и слушается

```yaml
test:
  port: 5432
  type: tcp
```

### Для Ansible

Типы тестов

- http

Проверка HTTP endpoint

```yaml
test:
  http:
    port: 3000
    path: /
    scheme: http
```

Параметры:

- port — порт сервиса
- path — URL путь (по умолчанию /)
- scheme — протокол (http или https)

Выполняется HTTP-запрос и проверяется код ответа

- tcp

Проверка TCP-порта

```yaml
test:
  tcp:
    port: 5432
```

Проверяет через ss, что сервис слушает порт

- port

Проверка, что порт слушается

```yaml
test:
  port:
    port: 5432
```

- systemd (для ansible)

Проверка systemd сервиса

```yaml
test:
  systemd:
    service: nginx
```

Если service не указан — используется имя сервиса.

- custom

Произвольная команда

```yaml
test:
  custom:
    cmd: echo OK
    expect: OK
```

- cmd — команда
- expect — ожидаемая строка в выводе


## Пример 

```yaml
my-project:
  type: docker
  host: localhost
  path: /opt/app

  dependencies:
    nginx:
      enabled: true
      port: 8080
      test:
        port: 80
        type: tcp

    postgres:
      enabled: true
      test:
        port: 5432
        type: http
```

## Добавление репозитория с помощью Git 

Для Клонирования гит репозиториев необходимо, чтобы в репозитории проекта присутствовал файл `config.yml`.

Этот файл используется для автоматической интеграции проекта в систему.


## Возможные виды ссылок

### 1. Открытые репозитории (HTTPS)

```bash
https://github.com/user/project.git
```

- не требует авторизации
- для публичных репозиториев

### 2. Через Personal Access Token

```bash
https://<TOKEN>@github.com/user/project.git
```

Пример:

```bash
https://ghp_xxxxxxxxxxxxx@github.com/user/project.git
```

- токен заменяет пароль
- токен не сохраняется в config.yml

### 3. SSH

```bash
git@github.com:user/project.git
```

- подходит для приватных и публичных репозиториев
- используется SSH-ключ
- ключ должен быть добавлен на сервер

### Как это работает

1. Пользователь вводит ссылку на Git-репозиторий в UI  
2. Нажимает кнопку добавления проекта  
3. Система выполняет:
   - клонирование или обновление репозитория (git clone / git pull)
   - поиск файла `config.yml` внутри репозитория
   - объединение (merge) найденного конфига с основным `config.yml`

### Требования к репозиторию

- в корне репозитория должен быть файл:

```bash
config.yml
```

Файл должен быть составлен в соответствии с правилами, описанными выше в разделе "Файл config.yml".

### Базовое расположение

По умолчанию репозиторий сохраняется в:

```bash
/tmp/<repo_name>
```