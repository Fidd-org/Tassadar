# Offline PXC: Debian 13, rootless Podman, 3 ноды

Один кластер `pxc-1..3`. Контроллер подключается **напрямую по SSH** через inventory.
OpenTofu, S3, bastion и GitHub Secrets не нужны. Все операции запускаются локально
на вашем Linux-компьютере с Ansible, в одной сети с физическими серверами;
GitHub workflows в этом сценарии не используются. Закреплённый образ PXC 8.0.46,
Linux amd64; автоматического обновления образа или перехода с rootful нет.

## Локальное меню

После подготовки серверов, inventory и SSH по разделам 1–3 откройте на контроллере:

```bash
cd ansible/offline
./pxc.sh
```

Пункт 1 или `./pxc.sh configure` задаёт пути и ID кластера. Enter оставляет
текущее значение. Относительные пути считаются от рабочего каталога при настройке.
Без профиля используются `local/inventory.yml`, `local/known_hosts`,
`bundles/pxc-8.0.46`, ключи агента и ID `main` относительно каталога скрипта.
`public_key` — необязательный путь к публичному ключу для выбора ключа агента.
`local/profile.json` хранит только пути и ID. Используйте один ID и один каталог
состояния для всех операций над кластером, в том числе при смене inventory.
Пункт 2 требует интернета и skopeo на контроллере. Если комплект уже есть, пропустите его.

Короткие команды из того же каталога:

```bash
./pxc.sh check
./pxc.sh deploy
./pxc.sh status --with-sql
./pxc.sh verify
./pxc.sh history
```

Пункты 7 и 8 запрашивают номер ноды и разовое подтверждение остановки или SST.
Без подтверждения операция отменяется. Прямые команды по-прежнему требуют
`--node` и `--allow-stop` или `--allow-sst`. Журнал показывает до 20 последних
событий обслуживания, замены и таймаутов. При заданном `PXC_ROOT_PASSWORD`
`status` запрашивает SQL автоматически. После прерывания проверьте `status`.
Замена сервера доступна отдельной командой из раздела 7.

При запуске без inventory явные флаги имеют приоритет над профилем.
Если передать inventory позиционным аргументом, профиль полностью игнорируется.
Для таких вызовов по умолчанию используются ID `main` и `~/.ssh/known_hosts`.
Явно передайте свои `--cluster-id`, `--known-hosts` и при необходимости `--bundle`.

## 1. Подготовить ноды один раз

На каждом физическом сервере — **Debian 13 amd64**, systemd и cgroup v2.
Администратор заранее устанавливает пакеты со всеми зависимостями из доверенного
локального репозитория или подготовленного набора DEB:

| Пакет/компонент | Для чего нужен |
|---|---|
| **Podman ≥4.9.0 с Quadlet** | Rootless контейнер и генерация user systemd units; живой прогон выполнен на 5.4.2 |
| `crun` или `runc` | OCI runtime; роль проверяет фактическую работу контейнера |
| `uidmap` | Команды `newuidmap` и `newgidmap` для rootless UID/GID mapping |
| `systemd`, `dbus-user-session` | `systemctl --user`, `loginctl`, работающий пользовательский D-Bus |
| `python3`, `bash` | Удалённые модули Ansible, проверки и SQL wrapper |
| `util-linux`, `coreutils` | В частности `findmnt` и `timeout` |
| `openssh-server` с SFTP | Прямое SSH-подключение и передача файлов от контроллера |

Нужны поддержка seccomp в ядре/runtime, свободные subuid/subgid и включённый
linger для сервисного пользователя (ниже). Контейнерные проверки требуют
read-only root, UID 1001, нулевые capabilities и no-new-privileges.
[Quadlet требует cgroup v2](https://docs.podman.io/en/v4.9.3/markdown/podman-systemd.unit.5.html).
Наличие версии Podman само по себе не заменяет проверки runtime.
Offline-модуль **не устанавливает системные пакеты**, не использует sudo для
установки PXC и не отключает seccomp.

AppArmor-профиль контейнера в rootless Podman не гарантируется: это известное
[ограничение upstream](https://github.com/podman-container-tools/podman/issues/15874).
Модуль не объявляет AppArmor enforcing и не меняет системные профили/параметры.
Его обязательность требует отдельной настройки и проверки на вашей ОС.

Подключаться нужно одним непривилегированным пользователем, например `pxcadmin`,
с одинаковым домашним каталогом на всех нодах. Его публичный SSH-ключ уже должен
быть в `authorized_keys`. Пользователю нужны свободные диапазоны не менее 65536
ID в `/etc/subuid` и `/etc/subgid`; администратор назначает их до установки.

На **каждом сервере**, администратор после подключения и монтирования отдельного
ext4-диска (пример: он смонтирован в `/data`):

```bash
sudo loginctl enable-linger pxcadmin
sudo install -d -o pxcadmin -g pxcadmin -m 0700 /data/percona
```

Смонтируйте диск постоянно по UUID через `/etc/fstab`. Роль не форматирует диски,
не монтирует неизвестные разделы и не выполняет рекурсивный `chown` существующих
данных. Каталог должен принадлежать SSH-пользователю. Корневой диск ОС,
симлинки, вложенные mounts и сменившийся UUID не принимаются.

Между нодами нужны TCP 4567/4568/4444 (Galera/IST/SST); TCP 3306 — клиентам БД,
если они нужны. SSH нужен от контроллера к каждой ноде. Межузловые адреса —
`ansible_host`; все три IPv4 должны быть доступны и контроллеру, и друг другу.
На VM не должно быть другой Percona/MySQL или занятых этих портов.

## 2. Подготовить контроллер и SSH

Все следующие команды выполняются **на Linux-контроллере из корня Tassadar**.
На нём нужны Bash, **Python ≥3.12** с `venv`/`pip`, `openssh-client`, coreutils
и **ansible-core 2.21.5** из `ansible/requirements.txt`. Для скачивания образа
на машине с интернетом дополнительно нужен `skopeo`; Podman на контроллере
не требуется. Linux-контроллер может работать и в WSL.

В терминале контроллера:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r ansible/requirements.txt
```

Подключите PKCS#11-токен к **локальному** `ssh-agent`. Если агент уже подключён,
достаточно проверить `ssh-add -l`. Иначе:

```bash
eval "$(ssh-agent -s)"
ssh-add -s /путь/к/библиотеке-pkcs11.so
ssh-add -l
```

PIN вводится в запросе `ssh-add`, в inventory/скриптах его нет. Ansible пользуется
`SSH_AUTH_SOCK`; приватный ключ остаётся на токене. Agent forwarding выключен.
Подключение PKCS#11 через опцию SSH не требуется после загрузки в агент.

```bash
mkdir -p ansible/offline/local
cp ansible/offline/inventory.example.yml ansible/offline/local/inventory.yml
```

В `ansible/offline/local/inventory.yml` опишите свои три сервера:

```yaml
all:
  children:
    pxc:
      vars:
        ansible_user: pxcadmin
        ansible_port: 22
        ansible_connection: ssh
        ansible_python_interpreter: /usr/bin/python3
        pxc_data_path: /data/percona
      hosts:
        pxc-1:
          ansible_host: 192.0.2.11
        pxc-2:
          ansible_host: 192.0.2.12
        pxc-3:
          ansible_host: 192.0.2.13
          # pxc_data_path: /data/percona-new
          # ansible_port: 2222
```

- Сохраните группу `pxc` и alias `pxc-1`, `pxc-2`, `pxc-3`: текущая реализация
  ожидает именно их. Примерные IP замените реальными IPv4 локальной сети,
  доступными контроллеру и всем трём нодам; они используются и для Galera.
- `ansible_user` — один непривилегированный пользователь с одинаковым home на
  всех серверах. Числовые UID могут отличаться; при переносе диска UID/GID
  владельца данных необходимо сохранить.
- `ansible_port` — SSH-порт, общий или переопределённый под хостом.
- `pxc_data_path` — каталог на уже смонтированном отдельном ext4-разделе.
  Общий путь можно переопределить под хостом; в контейнере это `/var/lib/mysql`.
- Приватные ключи, PIN и пароль БД в inventory не добавляйте. SSH использует
  локальный agent, пароль БД передаётся отдельно.

Проверить структуру inventory **на контроллере**, без подключения к серверам:

```bash
ansible-inventory -i ansible/offline/local/inventory.yml --graph
```

В `ansible/offline/local/known_hosts` положите **проверенные** SSH host keys всех
трёх серверов, полученные у администратора. Для нестандартного порта формат
`[IP]:PORT`. Один `ssh-keyscan` без сверки fingerprint не подтверждает сервер.
Скрипт проверяет ключи только по выбранному файлу known_hosts. При его изменении
SSH открывает новое соединение. Личный SSH-конфиг и системный список ключей
серверов не используются.
Контроллер закрепляет SSH executable/args через extra vars, поэтому одноимённые
параметры inventory не могут отключить эту проверку.
Если в агенте много ключей, добавьте `--public-key /путь/token.pub` к командам ниже.
Это **публичный**, не приватный ключ для выбора нужной identity.

## 3. Скачать и перенести комплект

На **контроллере с интернетом** установите `skopeo`, затем:

```bash
bash ansible/offline/prepare-bundle.sh ansible/offline/bundles/pxc-8.0.46
```

Внутри `prepare-bundle.sh`: `skopeo copy --preserve-digests` скачивает pinned
manifest и layers в OCI archive; `bundle.py` проверяет digest каждого blob,
исходный manifest, платформу и UID образа, сохраняет `bundle.json` с SHA256.
Обычный `podman save` может изменить manifest digest — здесь он не используется.

Если offline-контроллер другой, перенесите **весь** каталог комплекта и репозиторий
туда разрешённым способом. На целевых VM интернет не нужен.

## 4. Проверить и развернуть

```bash
bash ansible/offline/pxc.sh check ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts

bash ansible/offline/pxc.sh deploy ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts \
  --bundle ansible/offline/bundles/pxc-8.0.46
```

`check` проверяет SSH, Debian/архитектуру, rootless Podman, linger и диск.
Интерактивный `deploy` спрашивает пароль root БД дважды без отображения, включая
повторный deploy. При несовпадении playbook не запускается. `verify`, `stop-node`
и `recover` запрашивают текущий пароль один раз; `check` пароль не использует.
Пароль: ≥20 символов, без одинарной кавычки,
обратного слеша, переноса строк и пробелов по краям. Для автоматизации
можно передать `PXC_ROOT_PASSWORD` через защищённое окружение; в аргументы/файлы
скрипт пароль не записывает. SQL-команды ограничены таймаутом 30 секунд. Смена этого значения не меняет пароль существующей БД.

При первом deploy архив копируется Ansible по SSH, SHA256 сверяется на VM,
`podman load` загружает его в **пользовательское** хранилище. Образ дополнительно
проверяется по immutable image ID. У нод нет `pull`, APT или sudo fallback.

Далее: bootstrap пустой `pxc-1` → последовательный join `pxc-2/3` → переключение
первой ноды на обычный unit → общий UUID, Primary/Synced и запись/чтение на всех
нодах. Общая проверка создаёт `tassadar_health.replication_probe`, если таблицы
нет. Перед записью сверяет маркер и структуру на всех нодах; при несовпадении
останавливается. Читает и удаляет только строки с UUID текущего прогона,
включая попытку очистки после ошибки. Старую `percona.example` не изменяет.
Повторный deploy здорового кластера только проверяет его: без reinstall/restart.
Частичный или нездоровый кластер не bootstrappится повторно.

```bash
bash ansible/offline/pxc.sh verify ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts
```

## 5. Посмотреть состояние

В терминале контроллера, из корня Tassadar:

```bash
bash ansible/offline/pxc.sh status ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts

bash ansible/offline/pxc.sh status ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts --with-sql --json
```

Без `--with-sql` пароль не запрашивается; если `PXC_ROOT_PASSWORD` уже передан,
он используется для SQL. `--with-sql` требует текущий пароль БД. Отчёт показывает
SSH, unit/container, rootless Podman, диск/UUID, а при доступном SQL —
Primary/Synced, размер, имя, UUID кластера и `datadir`. Ошибка пароля (`auth_failed`) отличается
от недоступности SSH и ошибки SQL. `--json` даёт структурированный отчёт.
Также выводятся этап последней замены и `maintenance` (нода, фаза и `until`
в секундах Unix). Предупреждения идут в stderr, в том числе при `--json`.
Код 0 означает построение отчёта; здоровье оценивается по полям нод.
`status` не запускает/останавливает PXC, не устанавливает пакеты и не пишет в БД.

### Диагностика за один запуск

На контроллере из каталога ansible/offline выберите пункт 10 или выполните:

~~~bash
./pxc.sh diagnose
./pxc.sh diagnose --json
~~~

Команда запрашивает пароль MySQL, если PXC_ROOT_PASSWORD не задан. Она собирает
состояние через status, выполняет только чтение SQL и не управляет сервисами.
Для проверки образа по локальному комплекту дополнительно передайте --bundle ПУТЬ.
Без него сравниваются идентификаторы образов на нодах между собой.

| decision | Что означает |
|---|---|
| healthy | Три Synced в одном Primary, проверки окружения пройдены |
| candidate | Одна нода остановлена, две согласованы в Primary размера 2. Требуется повторная проверка перед recovery |
| wait | Запуск, остановка или синхронизация. Повторите диагностику позже |
| blocked | Проверьте reason и nodes. Возможны maintenance, незавершённая замена, сбой SSH или SQL, расхождение UUID или потеря кворума |

Код выхода 0 означает healthy, 3 — получено любое другое решение, 1 или 2 —
ошибка запуска или аргументов. Это разовая оценка. Автоматического перезапуска
и фонового опроса нет. Если SST ещё не даёт прочитать SQL, результат может
быть blocked. Проверяйте состояние вручную, не прерывая перенос данных.

Из другого Python-модуля с каталогом ansible в пути импорта:

~~~python
from offline.diagnostics import diagnose

# snapshot — декодированный JSON актуальной команды ./pxc.sh status --with-sql --json
report = diagnose(snapshot)
print(report["decision"], report["reason"], report["candidate"], report["nodes"])
~~~

Функция не требует Ansible и SSH. Она принимает отчёт schema 1 для pxc-1..3
с полями nodes, maintenance и last_replacement. Необязательные аргументы
expected_uuid и expected_image фиксируют ожидаемую историю и ID образа.
Для других способов запуска PXC потребуется адаптер данных окружения.
Сохранённый отчёт не подтверждает текущее состояние кластера.

### Предварительный план восстановления

На контроллере из каталога `ansible/offline` выберите пункт 11 или выполните:

~~~bash
./pxc.sh recover-auto --dry-run
./pxc.sh recover-auto --dry-run --json
~~~

Команда запускает свежую диагностику с SQL. Только при решении `candidate`
показывает ноду, двух участников Primary, UUID, риск перезаписи данных при SST
и последовательность будущих действий. Для `healthy`, `wait` и `blocked`
список действий пуст. Коды выхода совпадают с `diagnose`, включая 3 для кандидата.
Необязательный `--bundle ПУТЬ` проверяет локальный комплект и соответствие образов.
Проверки сети между нодами и тестовые записи сюда не входят.

Режим просмотра не запускает recovery, не продлевает обслуживание и не расходует
попытки. Действуют обычные локальные блокировки. План отражает один момент времени.
Для повторного использования в Python вызовите
`offline.diagnostics.recovery_plan(snapshot)` с тем же входом, что у `diagnose`.

### Восстановление с автоматическим выбором ноды

Из `ansible/offline` выберите пункт 12 или запустите в терминале:

~~~bash
./pxc.sh recover-auto
~~~

Нужны SSH-агент, доступ к SQL и проверяемый OCI-комплект из профиля или
`--bundle`. Команда показывает план только для одной остановленной ноды
при двух согласованных участниках Primary. Проверьте ноду, UUID кластера
и диска. Enter отменяет операцию. Ответ `y` или `да` разрешает одну попытку
с возможной перезаписью данных этой ноды при SST. Выбор через `--node`,
заранее заданные разрешения и `--json` для этого режима не принимаются.

После подтверждения контроллер повторяет диагностику. Если нода вернулась
сама, перезапуска не будет. Смена кандидата, истории, диска или файлов
подключения отменяет согласие. Playbook `recover` проверяет кворум перед
изменениями и репликацию после возврата. Затем контроллер проверяет все
три ноды и записывает результат в `history`.

При начальном `wait` команда наблюдает за переходом с таймаутами запуска
и синхронизации, без вмешательства. Если состояние требует ремонта, запустите
команду заново. Для ноды в maintenance используйте ручной `recover` из раздела 6.
Код 0 означает здоровый кластер, 3 — отмену, блокировку или неподтверждённый
результат, 1 — ошибку, 2 — неверные аргументы, 130 — прерывание.
После сбоя или Ctrl+C проверьте `./pxc.sh status --with-sql` и `./pxc.sh history`.
### Инциденты и повторные попытки

На контроллере из `ansible/offline`:

~~~bash
./pxc.sh history
./pxc.sh status --with-sql --json
./pxc.sh diagnose
~~~

Одна попытка `recover-auto` на открытый инцидент. После подтверждения и повторной
проверки контроллер сохраняет ID инцидента, ноду, UUID кластера и диска **до**
запуска playbook. Обычная отмена до запуска не расходует попытку.
Пока инцидент открыт, повторный запуск диагностирует кластер и блокирует новую
попытку для любой ноды. Dry-run показывает `incident_open` и не меняет счётчики.
`diagnose` оценивает здоровье независимо от лимита. JSON содержит поле `incident`.

После успешного восстановления повторите `./pxc.sh diagnose` через пять минут.
Для закрытия нужны две успешные проверки с интервалом от 300 секунд, с теми же
UUID кластера и диска. Первая проверка входит в успешный recovery. Учитываются
`diagnose`, `recover-auto` и `status` с SQL. Нездоровый результат сбрасывает
отсчёт. Между проверками фонового наблюдения нет.

После ошибки, таймаута, Ctrl+C или незавершённого `auto_started` закрытие ручное.
Проверьте ноду, убедитесь, что предыдущий playbook и SST завершены, устраните
причину отказа. Выберите пункт 13 или выполните `./pxc.sh close-incident`
и введите полный ID показанного инцидента. Enter отменяет действие.
Закрытие только снимает ограничение. Для новой попытки снова нужны диагностика
и отдельное подтверждение SST. Плановое обслуживание завершается отдельно.

В каталоге состояния кластера `incidents.json` хранит последний инцидент,
`events.jsonl` — историю с ID, временем и фазами. Пункт 9 показывает последние
20 событий. Лимит относится к `recover-auto` на одном контроллере с тем же
`--cluster-id` и `--state-dir`. Сохраняйте эти файлы при переносе контроллера.
Ручные `recover` и `replace-node` остаются отдельными операциями.

## 6. Остановить и вернуть одну ноду

Команды выполняются **в вашем локальном терминале, из корня Tassadar**, с тем
же активированным Ansible и `ssh-agent`. Это не операции GitHub Actions:

```bash
bash ansible/offline/pxc.sh stop-node ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts --node pxc-3 --allow-stop

bash ansible/offline/pxc.sh recover ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts \
  --bundle ansible/offline/bundles/pxc-8.0.46 --node pxc-3 --allow-sst
```

`pxc.sh` → `controller.py` → локальный `ansible-playbook` → прямой SSH к нодам.
Playbooks: `ansible/playbooks/offline/stop-node.yml` и
`ansible/playbooks/offline/recover.yml`. Изменения выполняются только на серверах
из вашего inventory. Обе операции требуют SSH-доступности выбранной ноды.

`stop-node` под блокировкой сохраняет намерение в `maintenance.json` **до** SSH.
После проверки кворума удаляет `cluster-ready` до остановки пользовательских
units, затем проверяет оба unit, отсутствие работающего контейнера и двух
Synced участников одного Primary. VM, образ и данные не удаляются.
`stop_requested` или `stop_failed` не подтверждают остановку: проверьте `status`.
Повторный `stop-node` для той же ноды с `--allow-stop` заново проверит условия
и обновит срок. Пока обслуживание не завершено, нельзя выполнить `deploy`
или начать обслуживание другой ноды.

Все значения — положительные целые числа в секундах:

| Операция | Параметр | По умолчанию |
|---|---|---|
| `stop-node` | `--maintenance-timeout` | 3600 |
| `recover`, `replace-node` | `--start-timeout` | 900 |
| `recover`, `replace-node` | `--sync-timeout` | 1800 |
| `recover`, `replace-node` | `--poll-interval` | 10 |

При первом обращении к контроллеру после истечения срока появится
`maintenance_expired` в статусе и журнале. Фонового таймера нет. Истечение
срока не запускает ноду. Только успешный ручной `recover` или `replace-node`
для этой ноды завершает обслуживание; ошибка его не снимает.

Для остановки и восстановления `recover` требует две здоровые ноды одного
two-node Primary и доступный по SSH target. Состав, имя кластера, `datadir`,
исходный UUID и состояние target проверяются повторно после передачи образа
и непосредственно перед остановкой. Если все три ноды уже Synced в исходном
кластере, повторный restart/SST не нужен: выполняется проверка. Отдельный
Primary или незавершённый переход не разрешают остановку. `--allow-sst`
разрешает state transfer, который может перезаписать данные **выбранной ноды**.
После join повторяются проверки здоровья и репликации. Сроки ожидания запуска
unit и синхронизации отсчитываются на целевой ноде монотонными часами, включая
запросы и паузы. Это не лимит на всю CLI-команду: SSH, подготовка образа и
финальная проверка идут отдельно. При таймауте контроллер сообщает об ошибке
и записывает событие в журнал. Он не останавливает unit и SST. Проверьте
`status --with-sql` перед повторной попыткой.

Для **замены сервера**: сначала остановите/изолируйте старую машину, чтобы она
не вернулась сама; подготовьте запасной физический сервер, пользователя и диск как
в п.1. Обновите IP этого alias в inventory и проверенный host key, запустите
`recover`. Можно подключить прежний диск либо пустой отдельный диск для SST.
При повторном использовании диска сохраните числовые UID/GID сервисного
пользователя. Данные rootful PXC нельзя неявно конвертировать в rootless;
для такого перехода нужен отдельный перенос или пустой диск с SST.
Роль не управляет питанием, установкой ОС и заменой оборудования; адреса остальных нод после
recovery обновляются без их перезапуска.

Одновременно обслуживается только одна нода; остаётся три inventory alias.
Добавление четвёртой, фоновый авторемонт, fencing и полный
cluster recovery при потере кворума **не реализованы**. Нельзя лечить full outage
повторным `deploy`: bootstrap с существующими данными запрещён.
Все CLI-операции используют общую блокировку по `--cluster-id` (по умолчанию
`main`), включая разные копии inventory. Для одного кластера всегда используйте
одинаковые ID и `--state-dir`. Состояние по умолчанию:
`ansible/offline/local/clusters/main/`. Это один управляющий контроллер;
распределённой блокировки между компьютерами нет.

## 7. Заменить готовым запасным сервером

Подготовку ОС, Podman, пользователя и диска выполняет **ваш администратор** по
п.1. OFF-01 проверяет готовность, не использует sudo, не монтирует и не форматирует
диск. Подготовьте существующий каталог с верным владельцем. Учётка/home остаются
такими же; для перенесённого раздела сохраняются числовые UID/GID.

1. Остановите старую ноду через `stop-node`, если SSH доступен. Администратор
   независимо изолирует старую машину, чтобы она не вернулась сама. Для
   недоступного сервера используется внешнее управление/физическая изоляция.
2. Скопируйте шаблон **на контроллере** и заполните параметры запасного сервера:

```bash
cp ansible/offline/replacement.example.json ansible/offline/local/replacement.json
```

```json
{
  "ansible_host": "192.0.2.23",
  "ansible_port": 22,
  "pxc_data_path": "/data/percona-new",
  "pxc_data_uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
  "ssh_host_key": "ssh-ed25519 REPLACE_WITH_VERIFIED_BASE64_PUBLIC_HOST_KEY"
}
```

IP, путь и UUID замените реальными. UUID берётся командой `findmnt -no UUID -T /data/percona-new` на запасном
сервере; путь должен лежать на отдельном ext4.
`ssh_host_key` — проверенный **публичный ключ SSH-сервера**, полученный от
администратора по доверенному каналу, отдельно от клиентского PKCS#11-ключа.
Текст `REPLACE_...` нужно заменить настоящим base64 ключа.

3. Запустите локально с текущим паролем кластера:

```bash
bash ansible/offline/pxc.sh replace-node ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts \
  --bundle ansible/offline/bundles/pxc-8.0.46 --node pxc-3 \
  --replacement ansible/offline/local/replacement.json \
  --old-node-isolated --allow-sst
```

`--old-node-isolated` подтверждает выполненную оператором изоляцию: флаг сам
машину не выключает. Нужны два здоровых Synced участника одного two-node Primary.
Проверяются готовность и UUID диска замены. Работающий PXC на запасном сервере
не перезаписывается. Если preflight не прошёл, исходные inventory/host keys
сохраняются. Здоровые участники не перезапускаются.

Для замены поддерживается standalone inventory из примера: `all → children →
pxc`, группа `vars` и три хоста. Неизвестные группы/поля отклоняются; они не
удаляются молча. Обновлённый файл записывается как JSON, совместимый с Ansible.
Текущие проверенные host keys других серверов сохраняются.

Исходные данные и SHA256 обоих файлов фиксируются до проверки запасного
сервера. При обнаружении чужих изменений запись блокируется; не редактируйте
файлы во время операции. Перед `complete` контроллер заново запрашивает статус
всех трёх нод и сверяет их с исходным UUID Galera.
Конфигурация обновляется под cluster lock: каждый файл заменяется атомарно,
согласованность пары inventory/known_hosts обеспечивается журналом. Сохраняются
копии `.before`/`.after`, этап в `replacement.json`, события в `events.jsonl`.
В них нет пароля БД или приватного ключа. При ошибке после начала recovery
автоматического отката данных и inventory нет. Продолжение:

```bash
bash ansible/offline/pxc.sh replace-node ansible/offline/local/inventory.yml \
  --known-hosts ansible/offline/local/known_hosts \
  --bundle ansible/offline/bundles/pxc-8.0.46 --node pxc-3 \
  --resume --old-node-isolated --allow-sst
```

`--resume` использует сохранённый план, новый descriptor не принимает. Сначала
завершается прерванное обновление файлов. Если target уже Synced в том же
кластере, повторный SST не запускается: сохраняются peer addresses и выполняется
`verify`. При частичном recovery повторяется восстановление выбранной ноды с
существующими guards. Чужие изменения файлов и другая история UUID блокируют
продолжение. При незавершённой замене `deploy`/`stop-node`/обычный `recover`
заблокированы; доступны диагностика и явный `--resume`.

См. [план](PLAN.md). Фоновый авторемонт, BMC и масштабирование пока
не реализованы. Физический прогон OFF-01 и reattach прежнего диска не выполнены.

## Где что выполняется

| Файл | Назначение |
|---|---|
| `prepare-bundle.sh` → `bundle.py` | Онлайн-контроллер: скачивание и проверка OCI комплекта |
| `incidents.py` | Лимит попыток и закрытие инцидента под блокировкой кластера |
| `pxc.sh` → `controller.py` → `runner.py` | Контроллер: agent/known_hosts/inventory, запуск `ansible-playbook` |
| `local_state.py`, `replacement.py` | Контроллер: cluster lock, journal и замена подготовленного сервера |
| `roles/pxc_offline/files/status.py` | Нода: read-only runtime/storage/SQL диагностика |
| `playbooks/offline/*.yml` | Выбранная последовательность check/deploy/verify/stop/recover |
| `roles/pxc_offline/tasks/image.yml` | VM: копирование, SHA256, rootless `podman load` и runtime probes |
| `roles/pxc_offline/templates/pxc.container.j2` | VM: user Quadlet, read-only root, keep-id и bind mount данных |
| `roles/pxc_offline/files/storage.py` | VM: отдельная файловая система/UUID, повторная проверка перед каждым стартом |

На ноде команды диагностики выполняются **тем же SSH-пользователем, без sudo**:

```bash
systemctl --user status pxc.service
journalctl --user -u pxc.service -n 100
podman ps
```

Конфигурация: `~/.local/share/tassadar-pxc/`, units:
`~/.config/containers/systemd/pxc*.container`. Через keep-id SSH-пользователь
соответствует mysql UID/GID 1001 внутри контейнера; host-данные не chown'ятся на
1001. Корень контейнера read-only; сокеты/PID/одноразовый bootstrap credential
находятся в `/run/user/UID`, временные файлы и рабочий лог — tmpfs. БД и TLS
материал кластера сохраняются на отдельном диске. Диск ОС самой VM остаётся rw.

Локальный прогон 13–15 декабря 2026: три Debian 13 VM, Podman 5.4.2, прямой
SSH через временный программный ключ в ssh-agent. После подготовки Podman
внешние NIC и маршруты отключены. Проверены deploy/репликация, повторный deploy
без рестартов, stop/recover, замена VM с новым IP, пустым диском и отдельным
путём данных, автозапуск и сохранность записей после перезагрузки. Физический PKCS#11-токен и перенос прежнего диска на новую VM
ещё не проверены.

17 декабря 2026 на трёх Debian 13 VM с rootless Podman 5.4.2 проверен
`recover-auto` с подтверждением оператора. При остановке одной ноды две
оставшиеся принимали записи. После восстановления все три ноды вернулись
в один Primary и прочитали все шесть контрольных записей. При потере SSH,
ошибке SQL-авторизации и остановке двух нод план действий оставался пустым.
После прерывания или таймаута повторную попытку блокировал открытый инцидент.
Длительный SST и полная остановка кластера в этот прогон не входили.

Локальные проверки из корня репозитория (активирован Ansible из requirements):

```bash
python3 ansible/tests/test_pxc_auto.py
python3 ansible/tests/test_pxc_menu.py
python3 ansible/tests/test_pxc_diagnostics.py
python3 ansible/tests/test_pxc_offline.py
python3 ansible/tests/test_pxc_offline_operations.py
bash .github/scripts/validate-ansible.sh
```

Для Ansible fixtures сохраните `/tmp/pxc-fixture.ini`:

```ini
[pxc]
pxc-1 ansible_connection=local
pxc-2 ansible_connection=local
pxc-3 ansible_connection=local
```

Запуск из корня репозитория:

```bash
(cd ansible && ansible-playbook -i /tmp/pxc-fixture.ini tests/pxc-offline.yml)
(cd ansible && ansible-playbook -i /tmp/pxc-fixture.ini tests/pxc-offline-operations.yml)
```

Каталог `ansible/` нужен для загрузки `ansible.cfg` и пути к ролям.
Эти тесты не запускают PXC и не подтверждают работу токена/целевых серверов.
