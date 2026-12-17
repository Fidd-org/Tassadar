"""Interactive front end for the same operations as the offline command line."""
from collections import deque
import json
from pathlib import Path
import re
import subprocess
import sys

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
    return input(message + " [y/N] ").strip().lower() in {"y", "yes", "д", "да"}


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
        print("Проверьте ноду и убедитесь, что recovery и SST завершены. Затем используйте close-incident.")


def close_incident(cluster_id, state_dir):
    with ClusterState(state_dir, cluster_id) as state:
        record = incidents.active(state)
        if not record:
            print("Открытых инцидентов нет.")
            return 0
        print("Кластер:", cluster_id, "UUID:", record["cluster_uuid"])
        print_incident(record)
        print("Закрытие разрешит новую попытку. Убедитесь, что предыдущая операция завершена.")
        if input("Введите ID инцидента для закрытия или Enter для отмены: ").strip() != record["id"]:
            print("Инцидент остаётся открытым.")
            return 3
        incidents.close(state, record["id"], "operator_closed")
        print("Инцидент закрыт. Восстановление не запускалось.")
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


def select(values):
    print(f"""
Tassadar · PXC · {values['cluster_id']}
Inventory  {values['inventory']}
SSH trust  {values['known_hosts']}
Bundle     {values['bundle']}

  1  Настройки                5  Состояние кластера
  2  Подготовить образ        6  Проверить репликацию
  3  Проверить серверы        7  Остановить ноду
  4  Развернуть кластер       8  Восстановить ноду
  9  Журнал событий          10  Диагностика кластера\n  0  Выход                   11  План восстановления (dry-run)\n                             12  Восстановление с подтверждением\n                             13  Закрыть инцидент
""")
    return input("Выберите операцию: ").strip()


def interactive(run):
    while True:
        values = profile()
        choice = select(values)
        if choice == "0":
            return
        if choice == "1":
            configure(values)
            continue
        if choice == "2":
            if confirm("Скачать образ через skopeo на этот компьютер?"):
                result = subprocess.run(["bash", str(BASE / "prepare-bundle.sh"), str(values["bundle"])])
                if result.returncode:
                    print("Не удалось подготовить образ.", file=sys.stderr)
            continue
        op = {"3": "check", "4": "deploy", "5": "status", "6": "verify",
              "7": "stop-node", "8": "recover", "9": "history", "10": "diagnose", "11": "recover-auto", "12": "recover-auto", "13": "close-incident"}.get(choice)
        if not op:
            print("Выберите номер из списка.")
            continue
        args = [op, "--dry-run"] if choice == "11" else [op]
        if op == "status" and confirm("Запросить пароль для SQL, если он не задан в окружении?"):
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
            if op in {"diagnose", "recover-auto", "close-incident"} and result.code == 3:
                continue
            if result.code:
                print(f"{op}: ошибка (код {result.code}).", file=sys.stderr)
            else:
                print(f"{op}: команда выполнена.")


def print_diagnosis(report, maintenance):
    messages = {
        "healthy": "Все три ноды синхронизированы в одном Primary.",
        "wait": "Идёт переход или синхронизация. Повторите диагностику позже.",
        "blocked": "Восстановление заблокировано. Проверьте состояние нод и журнал.",
        "candidate": "Возможна проверка для ручного восстановления.",
    }
    for node, state in report["nodes"].items():
        print(f"  {node}  {state}")
    print(messages[report["decision"]], "(" + report["reason"] + ")")
    if isinstance(maintenance, dict):
        print("Обслуживание:", maintenance.get("node"), maintenance.get("phase"))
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
