"""Interactive front end for the same operations as the offline command line."""
from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from textwrap import fill

import incidents
from local_state import ClusterState, atomic_write, owned_file

BASE = Path(__file__).resolve().parent
PROFILE = BASE / "local/profile.json"
DEFAULTS = {
    "inventory": BASE / "local/inventory.yml",
    "known_hosts": BASE / "local/known_hosts",
    "bundle": BASE / "bundles/pxc-8.0.46",
    "public_key": None,
    "cluster_id": "main",
}
NODES = ("pxc-1", "pxc-2", "pxc-3")


def validate(values):
    if not isinstance(values, dict) or values.keys() != DEFAULTS.keys():
        raise ValueError("Invalid profile fields")
    if not isinstance(values["cluster_id"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", values["cluster_id"]):
        raise ValueError("Invalid cluster ID")
    for key in ("inventory", "known_hosts", "bundle", "public_key"):
        if key == "public_key" and values[key] is None:
            continue
        if not isinstance(values[key], str) or not values[key].isprintable() or not Path(values[key]).is_absolute():
            raise ValueError("Expected an absolute path")
        values[key] = Path(values[key])
    return values


def profile():
    if not PROFILE.exists() and not PROFILE.is_symlink():
        return DEFAULTS.copy()
    owned_file(PROFILE)
    return validate(json.loads(PROFILE.read_text()))


def confirm(message):
    while True:
        answer = input(message + "\n[y/N · да/нет, Enter = нет] ").strip().lower()
        if answer in {"y", "yes", "д", "да"}:
            return True
        if answer in {"", "n", "no", "н", "нет"}:
            return False
        print("Введите «да» или «нет» (y/yes/д/да или n/no/н/нет).")


def request_sql_status():
    if os.environ.get("PXC_ROOT_PASSWORD"):
        print("Для проверки SQL использую пароль из окружения.")
        return True
    print("Состояние серверов проверяется всегда. Для SQL нужен пароль root MySQL.")
    return confirm("Дополнительно проверить MySQL и Galera?")


def configure(current):
    print("Enter — оставить значение. Для сброса публичного ключа введите -.")
    values = {}
    for key, old in current.items():
        value = input(f"{key} [{old or 'ssh-agent'}]: ").strip()
        if not value:
            values[key] = str(old) if old else None
        elif key == "cluster_id":
            values[key] = value
        elif key == "public_key" and value == "-":
            values[key] = None
        else:
            values[key] = str(Path(value).expanduser().absolute())
    try:
        validate(values.copy())
    except ValueError:
        print("Проверьте пути и cluster_id (латиница, цифры, дефис, подчёркивание). Изменения не сохранены.")
        return
    if confirm("Сохранить профиль " + str(PROFILE) + "?"):
        PROFILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(PROFILE, (json.dumps(values, indent=2) + "\n").encode())
        print("Профиль сохранён.")


def print_incident(record):
    if not record:
        return
    print(f"Инцидент {record['id']} · {record['node']} · попыток {record['attempt_count']}/1")
    print(f"Результат: {record['last_result']} · блокировка: {record['blocked_reason']}")
    if record["last_result"] == "auto_completed":
        print("Для проверки стабильности повторите diagnose через 5 минут.")
    else:
        print("Проверьте ноду и убедитесь, что recovery и SST завершены. Для снятия блокировки выберите пункт 13 или выполните ./pxc.sh close-incident.")


def close_incident(cluster_id, state_dir):
    with ClusterState(state_dir, cluster_id) as state:
        record = incidents.active(state)
        if not record:
            print("Открытых инцидентов нет.")
            return 0
        print("Кластер:", cluster_id, "UUID:", record["cluster_uuid"])
        print_incident(record)
        print("Вы разрешаете новую попытку recover-auto. Убедитесь, что предыдущая операция и синхронизация завершены.")
        if input("Введите ID инцидента, чтобы снять блокировку, или нажмите Enter для отмены: ").strip() != record["id"]:
            print("Блокировка остаётся в силе.")
            return 3
        incidents.close(state, record["id"], "operator_closed")
        print("Блокировка снята. Восстановление не запускалось.")
        return 0


def history(cluster_id, state_dir):
    with ClusterState(state_dir, cluster_id) as state:
        print_incident(incidents.active(state))
        path = state.path / "events.jsonl"
        if not path.exists():
            print("Событий пока нет.")
            return
        owned_file(path)
        with path.open() as stream:
            for line in deque(stream, maxlen=20):
                event = json.loads(line)
                print(event["time"], event["node"], event["phase"], event["operation"])


# Each item has a short hint for the menu and details shown before any prompt.
OPTIONS = {
    "1": ("Настройки", "Пути к файлам и ID кластера",
          "Укажите inventory, known_hosts, комплект PXC и при необходимости публичный ключ. "
          "Профиль сохранится локально после подтверждения. Пароли в него не входят."),
    "2": ("Подготовить Ansible и PXC", "Установить Ansible, подготовить образ",
          "На исходной системе скрипт установит Ansible в .venv и проверит архив PXC. "
          "Если архива нет, скачает образ через skopeo. На серверах ничего не изменится."),
    "3": ("Проверить серверы", "SSH, Debian, Podman, systemd и диски",
          "На всех трёх серверах проверяются доступ по SSH, Debian 13, rootless Podman, "
          "cgroup v2, пользовательский systemd и каталог данных на отдельном диске. "
          "MySQL для этой проверки не нужен."),
    "4": ("Развернуть кластер", "Установить PXC или проверить кластер",
          "На трёх пустых нодах Ansible загрузит образ, запустит первую ноду и присоединит остальные. "
          "Для здорового кластера выполнит только проверки, включая тестовую запись и чтение. "
          "При частичной установке остановится."),
    "5": ("Состояние кластера", "Серверы и, по выбору, MySQL и Galera",
          "В таблице серверов видны SSH, сервис PXC, контейнер и диск. "
          "Проверка SQL добавляет размер кластера, Primary, синхронизацию и UUID. "
          "Записей в БД не будет."),
    "6": ("Проверить репликацию", "Запись и чтение на трёх активных нодах",
          "Нужны все три активные ноды. Сначала проверяются общий UUID и состояние Primary/Synced. Затем каждая нода "
          "запишет одну строку в tassadar_health.replication_probe. Все три ноды должны "
          "прочитать все строки. В конце скрипт попытается удалить записи этого запуска."),
    "7": ("Остановить ноду", "Плановое обслуживание одной ноды",
          "Выберите ноду. После проверки двух остальных участников Ansible запретит автозапуск "
          "PXC на выбранной ноде и остановит её сервис. Сам сервер останется включённым. "
          "Для возврата ноды используйте пункт 8."),
    "8": ("Восстановить ноду", "Вы выбираете ноду для возврата",
          "Ansible проверит двух участников Primary и выбранную ноду, при необходимости "
          "присоединит её к кластеру и проверит репликацию. Полная синхронизация (SST) "
          "может перезаписать данные выбранной ноды."),
    "9": ("Журнал событий", "Открытый инцидент и до 20 событий",
          "Показывает локальную историю обслуживания, замены и восстановления с указанием "
          "времени, ноды и этапа. Подключение к серверам не требуется."),
    "10": ("Диагностика кластера", "Оценить состояние и найти отказ",
           "Скрипт сопоставит состояние серверов и данные Galera. Покажет, здоров ли кластер, "
           "нужно ли подождать, какая нода остановлена или что мешает восстановлению. "
           "Сервисы не перезапускаются."),
    "11": ("План восстановления (dry-run)", "Посмотреть действия без запуска",
           "После диагностики покажет кандидата, две оставшиеся ноды, UUID кластера и риск SST. "
           "При плановой остановке (пункт 7) используйте пункт 8. Если безопасного кандидата нет, план будет пустым. Тестовых записей и перезапусков не будет."),
    "12": ("Восстановление с подтверждением", "Скрипт сам предложит одну ноду",
           "После плановой остановки используйте пункт 8. Если одна нода остановилась вне обслуживания, "
           "а две синхронизированы в одном Primary, скрипт предложит "
           "восстановление. После согласия повторит диагностику, при сохранении условий запустит "
           "восстановление и проверит репликацию. SST может перезаписать данные ноды."),
    "13": ("Снять блокировку восстановления", "Разрешить повтор пункта 12 по ID",
           "Убедитесь, что прошлое восстановление и синхронизация завершены. Ввод ID закрывает "
           "локальный инцидент. Нода не запускается, режим обслуживания сохраняется."),
    "0": ("Выход", "Закрыть меню, оставить кластер работать",
          "Меню закрыто. Состояние серверов не изменилось."),
}


def select(values):
    print(f"""
Tassadar · PXC · {values['cluster_id']}
Inventory  {values['inventory']}
SSH trust  {values['known_hosts']}
Bundle     {values['bundle']}
""")
    for number, (title, hint, _) in OPTIONS.items():
        print(f"{number:>2}  {title:<32}  {hint}")
    return input("\nВыберите операцию: ").strip()


def pause():
    input("\nНажмите Enter, чтобы вернуться в меню… ")


def interactive(run):
    while True:
        values = profile()
        choice = select(values)
        if choice not in OPTIONS:
            print("Выберите номер из списка.")
            pause()
            continue
        title, _, detail = OPTIONS[choice]
        print(f"\n{title}\n{fill(detail, width=76, break_long_words=False)}")
        if choice == "0":
            return
        if choice == "1":
            configure(values)
            pause()
            continue
        if choice == "2":
            if confirm("Установить Ansible в .venv и проверить или скачать образ PXC?"):
                result = subprocess.run(["bash", str(BASE / "prepare-bundle.sh"), str(values["bundle"])])
                if result.returncode:
                    print("Не удалось подготовить Ansible и образ PXC.", file=sys.stderr)
                pause()
            continue
        op = {"3": "check", "4": "deploy", "5": "status", "6": "verify",
              "7": "stop-node", "8": "recover", "9": "history", "10": "diagnose", "11": "recover-auto", "12": "recover-auto", "13": "close-incident"}[choice]
        args = [op, "--dry-run"] if choice == "11" else [op]
        if op == "status" and request_sql_status():
            args.append("--with-sql")
        if op in {"deploy", "verify"} and not confirm(f"{op} включает тестовую запись в БД. Продолжить?"):
            continue
        if op in {"stop-node", "recover"}:
            node = input("Нода [1/2/3, Enter — отмена]: ").strip()
            if node in {"1", "2", "3"}:
                node = "pxc-" + node
            if node not in NODES:
                print("Операция отменена.")
                continue
            stop = op == "stop-node"
            question = (f"Остановить {node} для обслуживания?" if stop else
                        f"Восстановить {node}? SST может перезаписать данные этой ноды.")
            if not confirm(question):
                continue
            args.extend(["--node", node, "--allow-stop" if stop else "--allow-sst"])
        try:
            run(args, values)
        except SystemExit as result:
            # Code 3 already has a diagnostic, cancellation or safety message.
            if not result.code:
                if op != "status":
                    print(f"{op}: команда выполнена.")
            elif result.code != 3 or op not in {"diagnose", "recover-auto", "close-incident"}:
                print(f"{op}: ошибка (код {result.code}).", file=sys.stderr)
        pause()


def print_table(headers, rows):
    widths = [max(map(len, column)) for column in zip(headers, *rows)]
    for row in (headers, ["─" * width for width in widths], *rows):
        print("  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip())


def print_status(snapshot, sql_requested):
    nodes = sorted(snapshot["nodes"].items())
    print(f"\nСерверы · {snapshot['cluster_id']}")
    servers = []
    for name, report in nodes:
        ssh = {"reachable": "доступен", "unreachable": "нет связи"}.get(report.get("ssh"), "—")
        if report.get("probe"):
            ssh = "сбой проверки"
        disk = report.get("storage", {}).get("state", "—")
        servers.append((name, ssh, report.get("units", {}).get("pxc.service", "—"),
                        report.get("container", {}).get("state", "—"),
                        "отдельный" if disk == "separate_disk" else disk))
    print_table(("Нода", "SSH", "pxc.service", "Контейнер", "Диск данных"), servers)

    if sql_requested:
        print("\nMySQL и Galera")
        sql = [(name, report.get("sql", {})) for name, report in nodes]
        states = {"ok": "OK", "auth_failed": "ошибка входа", "timeout": "таймаут",
                  "query_failed": "ошибка запроса", "unavailable": "недоступен",
                  "not_requested": "пропущен"}
        rows = [(name, states.get(data.get("state"), data.get("state", "—")),
                 data.get("wsrep_cluster_status", "—"), data.get("wsrep_cluster_size", "—"),
                 data.get("wsrep_local_state_comment", "—")) for name, data in sql]
        print_table(("Нода", "SQL", "Компонент", "Участников", "Синхронизация"), rows)

        print()
        for label, key in (("Кластер", "wsrep_cluster_name"), ("UUID", "wsrep_cluster_state_uuid"),
                           ("Данные", "datadir")):
            values = [(name, data.get(key)) for name, data in sql if data.get(key)]
            if not values:
                continue
            if len(values) == len(nodes) and len({value for _, value in values}) == 1:
                print(f"{label:<9} {values[0][1]}")
            else:
                for name, value in values:
                    print(f"{label} · {name}  {value}")
    else:
        print("\nMySQL и Galera не проверялись. Для проверки выберите «да» в пункте 5.")

    maintenance = snapshot.get("maintenance")
    if maintenance:
        print_maintenance(maintenance)
    replacement = snapshot.get("last_replacement")
    if replacement:
        print(f"Замена · {replacement['node']} · {replacement['state']} · {replacement['phase']}")


def print_maintenance(maintenance):
    phases = {
        "stop_requested": "запрошена остановка",
        "stopped": "плановая остановка",
        "stop_failed": "ошибка остановки",
        "maintenance_expired": "срок обслуживания истёк",
    }
    phase = maintenance["phase"]
    deadline = datetime.fromtimestamp(maintenance["until"]).astimezone()
    print(f"Обслуживание · {maintenance['node']} · {phases.get(phase, phase)}")
    print(f"Срок · {deadline:%d.%m.%Y %H:%M:%S %z} · автоматического запуска по таймеру нет.")
    print(f"Для возврата {maintenance['node']} выберите пункт 8 (recover).")


def print_diagnosis(report, maintenance):
    messages = {
        "healthy": "Все три ноды синхронизированы в одном Primary.",
        "wait": "Идёт переход или синхронизация. Повторите диагностику позже.",
        "blocked": "Восстановление заблокировано. Проверьте состояние нод и журнал.",
        "candidate": "Возможна проверка для ручного восстановления.",
    }
    for node, state in report["nodes"].items():
        print(f"  {node}  {state}")
    if report["reason"] in {"maintenance", "maintenance_expired"} and maintenance:
        print("Во время обслуживания пункты 11 и 12 не предлагают восстановление.")
        print_maintenance(maintenance)
    else:
        print(messages[report["decision"]], "(" + report["reason"] + ")")
    if report["candidate"]:
        print("Кандидат:", report["candidate"], "— восстановление не запускалось.")


def print_plan(plan):
    print("Предварительный план · изменений в кластере нет.")
    if not plan["steps"]:
        print("Действий по восстановлению нет.")
        return
    target = plan["candidate"]
    print("Primary:", ", ".join(plan["survivors"]), "· UUID:", plan["cluster_uuid"])
    if not plan["bundle_checked"]:
        print("Локальный комплект не проверялся. Для проверки укажите --bundle.")
    steps = {
        "confirm_sst": f"Подтвердить риск перезаписи данных {target} при полном переносе (SST).",
        "validate_prerequisites": "Проверить комплект, диск, Podman, связь с обоими участниками и кворум.",
        "prepare_target": f"Подготовить образ и конфигурацию только на {target}.",
        "recheck_membership": "Повторно сверить Primary, UUID и состояние ноды. Если она вернулась, пропустить перезапуск.",
        "rejoin_target": f"При необходимости подключить {target} без bootstrap и дождаться Synced.",
        "verify_replication": "Проверить исходный UUID, три Synced и репликацию тестовых записей.",
        "persist_peers": "Сохранить адреса участников для последующих запусков.",
    }
    for index, step in enumerate(plan["steps"], 1):
        print(f"{index}. {steps[step]}")
