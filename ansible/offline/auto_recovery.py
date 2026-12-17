"""One interactive recovery under the controller's existing cluster and inventory locks."""
import time
import incidents

from diagnostics import recovery_plan
from local_state import digest
import menu


def recover_auto(args, state, runner, inventory, known_hosts, temp):
    image = runner.values["pxc_offline_image_id"]
    files = (inventory, known_hosts)
    original = [digest(path.read_bytes()) for path in files]

    def unchanged():
        return (original == [digest(path.read_bytes()) for path in files]
                and not state.read("configuration.json"))

    def observe(expected=None):
        snapshot = {"schema": 1, "nodes": runner.status(inventory, known_hosts),
                    "maintenance": state.maintenance(), "last_replacement": state.read("replacement.json")}
        plan = recovery_plan(snapshot, expected_uuid=expected, expected_image=image)
        return plan, snapshot

    def stop(message):
        print(message)
        return 3

    plan, snapshot = observe()
    menu.print_diagnosis(plan, snapshot["maintenance"])
    incident = incidents.active(state)
    if incident and plan["decision"] == "wait":
        incidents.observe(state, incident, snapshot, plan)
        menu.print_incident(incident)
    if plan["decision"] == "wait":
        # A transition is observation-only. Never inherit consent from an earlier state.
        syncing = "syncing" in plan["nodes"].values()
        deadline = time.monotonic() + (args.sync_timeout if syncing else args.start_timeout)
        print("Наблюдаю за переходом. Сервисы останутся без изменений.")
        while plan["decision"] == "wait":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return stop("Время наблюдения истекло. Проверьте status.")
            time.sleep(min(args.poll_interval, remaining))
            if time.monotonic() >= deadline:
                return stop("Время наблюдения истекло. Проверьте status.")
            if not unchanged():
                return stop("Конфигурация изменилась. Повторите диагностику.")
            plan, snapshot = observe()
            if not syncing and "syncing" in plan["nodes"].values():
                syncing = True
                deadline = time.monotonic() + args.sync_timeout
        menu.print_diagnosis(plan, snapshot["maintenance"])
        if not incident and plan["decision"] != "healthy":
            return stop("Состояние изменилось. Нужен новый запуск для выбора ноды.")
    if incident:
        remaining = incidents.observe(state, incident, snapshot, plan)
        if remaining:
            menu.print_incident(remaining)
            return stop("Новая попытка заблокирована. Проверьте history и diagnose.")
        print("Повторная проверка здоровья пройдена. Инцидент закрыт.")
        return 0
    if plan["decision"] != "candidate":
        return 0 if plan["decision"] == "healthy" else 3

    target = plan["candidate"]
    identity = plan["cluster_uuid"]
    disk = snapshot["nodes"][target]["storage"].get("filesystem_uuid")
    if not disk or not unchanged():
        return stop("Проверьте UUID диска, inventory и known_hosts.")
    menu.print_plan(plan)
    print(f"Кластер {args.cluster_id}, нода {target}, UUID диска {disk}")
    if not menu.confirm(f"Восстановить {target}? SST может перезаписать данные этой ноды. Разрешить?"):
        return stop("Восстановление отменено.")

    if not unchanged():
        return stop("Inventory или known_hosts изменён. Подтверждение отменено.")
    current, fresh = observe(identity)
    if not unchanged():
        return stop("Конфигурация изменилась во время повторной диагностики.")
    if current["decision"] == "healthy":
        print("Нода уже вернулась в исходный Primary. Перезапуск не требуется.")
        return 0
    if (current != plan or
            any(fresh["nodes"][name]["storage"] != old["storage"] or
                fresh["nodes"][name]["expected_cluster_name"] != old["expected_cluster_name"]
                for name, old in snapshot["nodes"].items())):
        menu.print_diagnosis(current, fresh["maintenance"])
        return stop("Состояние изменилось. Подтверждение отменено, recovery не запущен.")

    timeout = temp / "timeout"
    additions = {"pxc_recovery_node": target, "pxc_recovery_allow_sst": True,
                 "pxc_expected_cluster_uuid": identity, "pxc_auto_target_uuid": disk,
                 "pxc_timeout_report": str(timeout)}
    incident = incidents.begin(state, target, identity, disk)
    phase = "auto_interrupted"
    try:
        rc = runner.play("recover", inventory, known_hosts, additions)
        if rc:
            phase = "auto_failed"
            if timeout.is_file():
                phase = "auto_timed_out"
                print("Истекло время ожидания. Проверьте status перед повтором. SST не прерывался контроллером.")
            return 1
        phase = "auto_verification_failed"
        if not unchanged():
            return stop("Конфигурация изменилась. Итоговое состояние не подтверждено.")
        final, last = observe(identity)
        menu.print_diagnosis(final, last["maintenance"])
        if (final["decision"] != "healthy" or not unchanged() or
                last["nodes"][target]["storage"].get("filesystem_uuid") != disk or
                last["nodes"][target]["expected_cluster_name"] != snapshot["nodes"][target]["expected_cluster_name"]):
            return stop("Не удалось подтвердить восстановление исходного кластера. Проверьте status.")
        phase = "auto_completed"
        print(f"{target} восстановлена. Репликация проверена.")
        return 0
    finally:
        incidents.finish(state, incident, phase)
