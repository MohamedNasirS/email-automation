"""What happens when a candidate lands: who is told, and how.

Two deliveries, in this order, and the order is the point:

  1. **Write it down.** A row per recipient in the ``notifications`` collection.
     This is the one that survives the staff member being logged out, the
     browser being closed, Redis being down and the API restarting.
  2. **Push it.** A WebSocket event to whoever happens to be watching, for the
     toast. Best-effort by definition — it reaches open sockets and nothing
     else.
  3. **Send it to their phone.** The WhatsApp bot is asked to message the staff
     member on the number their account carries. Also best-effort, and last on
     purpose: it is the only one of the three that leaves this network, and the
     record it announces is already written by the time it runs.

Doing only (2) is what made the feature look broken: allocation happens on a
Gmail poll, the staff member it allocates to is usually not looking at the
screen that second, and the event went nowhere with no trace left behind.

Both the assigned staff member and the admins are told, because they need
different things from the same event — the staff member is being handed work,
the admin is watching the sync they just started actually produce something.
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from app.config import settings
from app.db import notifications as store
from app.db.notifications import NotificationRepository
from app.db.users import ADMIN_ROLE, UserRepository
from app.logging_config import get_logger
from app.staff_whatsapp import relay_assignment, relay_sla_breach

log = get_logger(__name__)


def _admin_ids(users: UserRepository) -> List[str]:
    return [user.id for user in users.list_admins()]


def _sla_recipient_ids(
    users: UserRepository,
    recipient_stage: str,
    alert: dict | None = None,
) -> List[str]:
    """The owner's branch manager for the first warning, only Yoosuf for escalation.

    A Royapettah profile warns Royapettah's manager and a Mount Road profile
    warns Mount Road's, using the same `branch_managers` rule that routes leave
    requests. When the owner's account cannot be found there is no branch to go
    by, so every manager is warned rather than none.
    """
    if recipient_stage == "manager":
        from app.branches import branch_managers  # imported here: branches pulls in the balancer

        staff_id = (alert or {}).get("assigned_staff_id")
        owner = users.get(staff_id) if staff_id else None
        if owner is None:
            return [user.id for user in users.list_managers()]
        return [user.id for user in branch_managers(owner, users)]
    if recipient_stage == "super_admin":
        target = settings.sla_super_admin_name.strip().casefold()
        return [
            user.id
            for user in users.list_admins()
            if user.name.strip().casefold() == target
        ]
    raise ValueError(f"Unknown SLA recipient stage: {recipient_stage}")


def notify_candidate_assigned(
    staff_id: str,
    candidate: dict,
    *,
    staff_name: str | None = None,
    repo: NotificationRepository | None = None,
    users: UserRepository | None = None,
    relay_whatsapp: bool = True,
) -> int:
    """Record and push "a candidate is now yours" / "a candidate arrived".

    Never raises. A notification that cannot be stored or delivered must not
    fail the ingestion that produced it: the candidate is already in Mongo and
    already allocated, and losing the profile to protect the pop-up about it
    would be exactly the wrong trade.

    Returns how many people were notified, which is what the tests assert on.
    """
    from app.api import websocket as ws  # imported here: routes import both ways

    name = candidate.get("full_name") or candidate.get("email") or "Unnamed candidate"
    candidate_id = candidate.get("id")
    notified = 0

    try:
        repo = repo or NotificationRepository()
        users = users or UserRepository()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not open the notification store (%s); pushing only", exc)
        repo = None

    # ---- the staff member who now owns it -------------------------------- #
    if repo is not None and staff_id:
        try:
            repo.record(
                staff_id,
                type=store.CANDIDATE_ASSIGNED,
                title="New candidate assigned",
                message=f"{name} was allocated to you.",
                candidate_id=candidate_id,
                candidate_name=name,
            )
            notified += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not store the assignment notification: %s", exc)

    try:
        ws.publish_event(ws.candidate_assigned_event(staff_id, candidate))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the assignment event: %s", exc)

    # ---- and the admins watching the sync -------------------------------- #
    owner = staff_name or "a staff member"
    admin_message = f"{name} was ingested and allocated to {owner}."
    if repo is not None:
        try:
            for admin_id in _admin_ids(users):
                repo.record(
                    admin_id,
                    type=store.CANDIDATE_INGESTED,
                    title="Candidate ingested",
                    message=admin_message,
                    candidate_id=candidate_id,
                    candidate_name=name,
                )
                notified += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not store the ingest notification for admins: %s", exc)

    try:
        ws.publish_event(ws.candidate_ingested_event(candidate, staff_name=owner))
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the ingest event: %s", exc)

    # ---- and their phone ------------------------------------------------- #
    # Last, and outside the count: `notified` is how many people this event was
    # *recorded* for, which the tests assert on, and a WhatsApp message that
    # went to somebody already counted is not a second person being told.
    #
    # `relay_assignment` swallows its own failures — see the module — so there
    # is deliberately no try/except around it here. Wrapping it would only
    # catch the import.
    if staff_id and relay_whatsapp:
        relay_assignment(candidate_id, staff_id)

    return notified


def notify_candidate_reapplied(
    staff_id: str,
    candidate: dict,
    *,
    job_title: str | None = None,
    country: str | None = None,
    newly_assigned: bool = False,
    repo: NotificationRepository | None = None,
) -> int:
    """Tell the owner that a candidate they already have applied again.

    `newly_assigned` is for a candidate whose owner had left: the person hearing
    this has just been given them, so it goes to their phone as well, as any
    allocation does. Never raises.
    """
    from app.api import websocket as ws  # imported here: routes import both ways

    name = candidate.get("full_name") or candidate.get("email") or "Unnamed candidate"
    job = ", ".join(part for part in (job_title, country) if part)
    message = f"{name} applied again for {job}" if job else f"{name} applied again on the website"
    if newly_assigned:
        message += ". They are now yours."
    notified = 0
    try:
        (repo or NotificationRepository()).record(
            staff_id, type=store.CANDIDATE_REAPPLIED, title="Applied again", message=message,
            candidate_id=candidate.get("id"), candidate_name=name,
        )
        notified = 1
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not store the applied-again notification: %s", exc)
    try:
        ws.publish_event({
            "type": store.CANDIDATE_REAPPLIED, "channel": "staff", "target_user_id": staff_id,
            "title": "Applied again", "message": message, "candidate": candidate,
        })
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the applied-again event: %s", exc)
    if newly_assigned:
        relay_assignment(candidate.get("id"), staff_id)
    return notified


def notify_candidate_rejected(
    *,
    reason: str,
    filename: str = "",
    from_addr: str = "",
    country: str = "",
    title: str = "",
    repo: NotificationRepository | None = None,
    users: UserRepository | None = None,
) -> int:
    """Record and push "a CV arrived and was refused".

    The admins only. A rejection is not work being handed to anybody — it is the
    sync reporting what it declined, which is the admin's question.

    This notification carries more weight than the others in this module,
    because it is the *only* trace the refusal leaves anywhere a recruiter
    looks. An accepted candidate is a row in the CRM whether or not the pop-up
    arrives; a refused one is a log line on a server. If somebody sent a CV and
    is waiting to hear back, this is what tells the desk it happened.

    Never raises, for the same reason as its neighbours: the mail has already
    been dealt with and failing here would only take the batch down.
    """
    from app.api import websocket as ws  # imported here: routes import both ways

    who = from_addr or "an unknown sender"
    label = filename or "a CV"
    title = title or ("Candidate rejected — other nationality" if country else "Candidate rejected")
    message = f"{label} from {who} was not ingested: {reason}"
    notified = 0

    try:
        repo = repo or NotificationRepository()
        users = users or UserRepository()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not open the notification store (%s); pushing only", exc)
        repo = None

    if repo is not None:
        try:
            for admin_id in _admin_ids(users):
                repo.record(
                    admin_id,
                    type=store.CANDIDATE_REJECTED,
                    title=title,
                    message=message,
                )
                notified += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not store the rejection notification: %s", exc)

    try:
        ws.publish_event(
            {
                "type": store.CANDIDATE_REJECTED,
                "title": title,
                "message": message,
                "filename": filename,
                "from_addr": from_addr,
                "country": country,
                "reason": reason,
            }
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the rejection event: %s", exc)

    return notified


def notify_work_assigned(
    staff_id: str,
    *,
    kind: str,
    title: str,
    message: str,
    repo: NotificationRepository | None = None,
) -> int:
    """Tell somebody that a website query or employer request is theirs. Never raises."""
    return _tell([staff_id], {"channel": "staff", "target_user_id": staff_id}, kind, title, message, repo)


def notify_admins_unassigned(
    kind: str,
    title: str,
    message: str,
    *,
    repo: NotificationRepository | None = None,
    users: UserRepository | None = None,
) -> int:
    """Tell the admins that work arrived and nobody could be given it. Never raises."""
    try:
        admins = _admin_ids(users or UserRepository())
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read the admins to tell (%s); pushing only", exc)
        admins = []
    return _tell(admins, {"channel": "admin", "target_role": ADMIN_ROLE}, kind, title, message, repo)


def notify_mailbox_problem(address: str, problem: str) -> int:
    """Tell every administrator that CVs sent to `address` are not arriving.

    Said once per outage (`app.mailboxes.Monitor`): nobody looks at the
    Configuration page to find out why it has been a quiet week.
    """
    return notify_admins_unassigned(
        store.MAILBOX_PROBLEM, "A mailbox has stopped working",
        f"CVs sent to {address} are not coming in. {problem}",
    )


def _tell(user_ids: List[str], audience: dict, kind: str, title: str, message: str,
          repo: NotificationRepository | None) -> int:
    """One bell entry per person, and one on-screen alert for the audience."""
    from app.api import websocket as ws  # imported here: routes import both ways

    notified = 0
    try:
        repo = repo or NotificationRepository()
        for user_id in user_ids:
            repo.record(user_id, type=kind, title=title, message=message)
            notified += 1
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not store the %s notification: %s", kind, exc)
    try:
        ws.publish_event({"type": kind, "title": title, "message": message, **audience})
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the %s event: %s", kind, exc)
    return notified


def publish_work_changed(event_type: str, record_id: str, owner_ids: List[str | None], *,
                         users: UserRepository | None = None) -> None:
    """Have open lists reload: the owners', the managers' and the admins'.

    Only the id travels. What changed is read back through the API, which decides
    what each person may see. Never raises.
    """
    from app.api import websocket as ws  # imported here: routes import both ways

    try:
        managers = [user.id for user in (users or UserRepository()).list_managers()]
        audience = list(dict.fromkeys(uid for uid in (*owner_ids, *managers) if uid))
        ws.publish_event({"type": event_type, "id": record_id, "channel": "work",
                          "target_user_ids": audience, "target_role": ADMIN_ROLE})
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the %s event: %s", event_type, exc)


def notify_sla_breaches(
    alerts: List[dict],
    threshold_hours: float,
    *,
    recipient_stage: str = "manager",
    repo: NotificationRepository | None = None,
    users: UserRepository | None = None,
) -> int:
    """Record and push the sweep's newly-breached profiles.

    The sweep runs on a beat timer, which means it fires at whatever o'clock the
    interval lands on — frequently with no admin watching. The modal is the
    urgent path; this is the one that is still there in the morning.

    Only *newly* breaching profiles reach here (see app.tasks.sla_checker), so
    the feed does not re-report the same overdue profile every few minutes.

    The manager warning goes to the owner's branch manager, so one sweep can
    have a different audience per profile. Alerts are grouped by who hears
    about them, and each group is recorded, pushed and relayed on its own.
    """
    groups: Dict[Tuple[str, ...], List[dict]] = {}
    try:
        users = users or UserRepository()
        for alert in alerts:
            recipients = tuple(_sla_recipient_ids(users, recipient_stage, alert))
            groups.setdefault(recipients, []).append(alert)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not resolve SLA notification recipients: %s", exc)

    return sum(
        _notify_sla_group(group, threshold_hours, recipient_stage, list(recipient_ids), repo)
        for recipient_ids, group in groups.items()
    )


def _notify_sla_group(
    alerts: List[dict],
    threshold_hours: float,
    recipient_stage: str,
    recipient_ids: List[str],
    repo: NotificationRepository | None,
) -> int:
    """Record, push and relay alerts that all go to the same people."""
    from app.api import websocket as ws

    notified = 0
    if alerts:
        try:
            repo = repo or NotificationRepository()
            count = len(alerts)
            hours = f"{threshold_hours:g}"
            if count == 1:
                alert = alerts[0]
                who = alert.get("assigned_staff_name") or "a staff member"
                what = alert.get("full_name") or alert.get("candidate_name") or "a profile"
                message = f"{what} has sat with {who} for over {hours} hours."
            else:
                message = f"{count} profiles have gone over the {hours}-hour review window."

            for admin_id in recipient_ids:
                repo.record(
                    admin_id,
                    type=store.SLA_ALERT,
                    title=f"{hours}-hour SLA breach",
                    message=message,
                    candidate_id=alerts[0].get("candidate_id") if count == 1 else None,
                    candidate_name=alerts[0].get("full_name") if count == 1 else None,
                )
                notified += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not store the SLA notification: %s", exc)

    try:
        for recipient_id in recipient_ids:
            event = ws.sla_alert_event(alerts, threshold_hours)
            event.pop("target_role", None)
            event["target_user_id"] = recipient_id
            event["recipient_stage"] = recipient_stage
            ws.publish_event(event)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not push the SLA event: %s", exc)

    # ---- and the admins' phones ------------------------------------------ #
    # `alerts` contains only newly breached profiles. The relay sends one
    # callback per profile because the approved bot template names one person.
    #
    # Outside `notified` for the same reason as the allocation relay: that
    # counts feed rows written, and an admin who was messaged as well was not
    # notified twice.
    relay_sla_breach(
        alerts,
        threshold_hours,
        recipient_stage=recipient_stage,
        recipient_ids=recipient_ids,
    )

    return notified
