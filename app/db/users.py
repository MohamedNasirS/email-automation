"""User accounts for the admin console.

One document per user in the ``users`` collection. Only the password *hash* is
ever stored — see app.core.security.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

from app.core.crm_ids import staff_code
from app.core.models import utcnow
from app.core.security import hash_password, verify_password
from app.db.mongo import get_db
from app.logging_config import get_logger

log = get_logger(__name__)

ADMIN_ROLE = "admin"
MANAGER_ROLE = "manager"
#: A branch manager who also countersigns money-affecting requests — paid
#: leave, LOP (unpaid leave) and Extra OT — from every branch. Everywhere a
#: branch manager is meant, a finance manager is one too (`MANAGER_ROLES`).
FINANCE_MANAGER_ROLE = "finance_manager"
STAFF_ROLE = "staff"
#: Roles that run a branch: they approve its staff and see its attendance.
MANAGER_ROLES = (MANAGER_ROLE, FINANCE_MANAGER_ROLE)
#: Roles on attendance and payroll, i.e. everyone except administrators.
EMPLOYEE_ROLES = (STAFF_ROLE, MANAGER_ROLE, FINANCE_MANAGER_ROLE)
ROLES = (ADMIN_ROLE, *EMPLOYEE_ROLES)
USERS_COLLECTION = "users"
USER_DELETIONS_COLLECTION = "user_deletions"
LEGACY_DEMO_STAFF_EMAIL = "staff@gmail.com"

#: Every page a permission can be granted for.
#:
#: The ids match the frontend's `NavId` exactly, because a permission that does
#: not name a real destination is a permission nobody can act on, and a
#: destination with no permission is a hole. Mirrored in
#: `frontend/src/lib/nav.ts`; adding a screen means adding it in both, and that
#: is deliberate — the alternative is a page that quietly defaults to visible.
PAGES = (
    "overview",
    "candidates",
    "candidate-entry",
    "tasks",
    "inbox",
    "attendance",
    "payroll",
    "staff",
    "job-orders",
    "mapping-candidates",
    "sourcing",
    "b2b-enquiries",
    "general-queries",
    "data-management",
    "users",
    "call-tracking",
    "configuration",
    "settings",
)

#: Pages only a Super Admin reaches, whatever anybody is granted. Call
#: Tracking shows every recruiter's calls, numbers and recordings side by side,
#: which is the administrator's view of the team and nobody else's; its API
#: answers only `require_admin`, so a grant here would open an empty page.
#: Configuration likewise: it connects numbers and holds mailbox passwords.
ADMIN_ONLY_PAGES = frozenset({"call-tracking", "configuration"})

#: Actions that can be granted independently of page visibility.  Keeping
#: these separate is important: seeing the staff directory is read access;
#: moving candidates between staff members changes ownership and needs its own
#: explicit permission.
ACTION_PERMISSIONS = (
    "reallocate-candidates",
)

#: What a role reaches without anybody granting it anything.
#:
#: An admin reaches everything: they are the account that hands out permissions,
#: and an admin who can lock themselves out of the page where permissions are
#: edited is a support call with no answer.
#:
#: A staff member reaches their own queue, document entry, and account settings.
#: Every *other* page is a grant, and
#: grants only ever add. This is the load-bearing decision in the whole
#: permission model: a grant cannot widen what a staff member is allowed to
#: *see* — `_staff_scope` in the API still restricts them to candidates
#: allocated to them — so ticking "Candidates" for a junior account shows them
#: their own work in a different screen, not the whole database's PII.
ROLE_DEFAULT_PAGES = {
    ADMIN_ROLE: set(PAGES),
    MANAGER_ROLE: set(PAGES) - {"users"} - ADMIN_ONLY_PAGES,
    FINANCE_MANAGER_ROLE: set(PAGES) - {"users"} - ADMIN_ONLY_PAGES,
    # "tasks" is on the staff floor rather than a grant: it is the list of
    # callbacks on the candidates already allocated to them, so an account that
    # can reach its own queue can reach the follow-ups that queue produced.
    # "mapping-candidates" is on the floor for the same reason: it is the job
    # order steps of their own allocated candidates, and nobody else's.
    # "inbox" is on the floor too, and for the same reason it is safe there:
    # the page shows the chats of the WhatsApp numbers an account owns or was
    # given (`app.inbox.store.can_use`), so with no number it shows nothing.
    # "general-queries" likewise: the website queries assigned to them.
    STAFF_ROLE: {
        "candidates", "candidate-entry", "tasks", "inbox", "mapping-candidates",
        "attendance", "payroll", "general-queries", "settings",
    },
}


def pages_for(role: str, granted: "list[str] | None" = None) -> list[str]:
    """The pages one account may reach: its role's floor, plus its grants."""
    allowed = set(ROLE_DEFAULT_PAGES.get(role, set()))
    allowed.update(
        p for p in (granted or [])
        if p in PAGES and (role == ADMIN_ROLE or p not in ADMIN_ONLY_PAGES)
    )
    return [p for p in PAGES if p in allowed]


def actions_for(role: str, granted: "list[str] | None" = None) -> list[str]:
    """The non-page actions an account may perform."""
    allowed = set(ACTION_PERMISSIONS) if role == ADMIN_ROLE else set()
    allowed.update(action for action in (granted or []) if action in ACTION_PERMISSIONS)
    return [action for action in ACTION_PERMISSIONS if action in allowed]


def get_users_collection():
    return get_db()[USERS_COLLECTION]


@dataclass
class User:
    id: str
    email: str
    name: str
    role: str
    # Public only for staff accounts; admins are not members of the allocation
    # roster and therefore do not need a staff identifier.
    staff_code: str = ""
    keywords: list[str] = None
    active: bool = True
    created_at: Optional[datetime] = None
    #: How to reach this person off the console. Free text on purpose: the
    #: roster is Indian, Gulf and occasionally European, and a format that
    #: rejects "+971 50 123 4567" or an extension is a format that gets worked
    #: around by typing the number into the name field.
    phone: str = ""
    branch: str = ""
    profile_photo: str = ""
    #: Extra pages this account may reach, beyond what its role already gives.
    #: Never a restriction — see `ROLE_DEFAULT_PAGES`.
    page_grants: list[str] = None
    #: High-impact actions granted independently of navigation access.
    action_grants: list[str] = None
    #: False for an employee who is on attendance and payroll but never signs
    #: in to the CRM: they cannot log in and are never allocated candidates.
    crm_access: bool = True
    #: When the account was last deactivated; None while it is active. Payroll
    #: keeps a deactivated employee up to and including this month so their
    #: final salary can still be worked out, paid and given a payslip.
    deactivated_at: Optional[datetime] = None

    def to_public(self) -> dict:
        """The shape sent to the browser — never includes the hash."""
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "staff_code": self.staff_code or (
                staff_code(self.id) if self.role in EMPLOYEE_ROLES else None
            ),
            "keywords": self.keywords or [],
            "phone": self.phone or "",
            "branch": self.branch or "",
            "profile_photo": self.profile_photo or None,
            "active": self.active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "page_grants": self.page_grants or [],
            "action_grants": self.action_grants or [],
            "crm_access": self.crm_access,
            "deactivated_at": self.deactivated_at.isoformat() if self.deactivated_at else None,
            # What the rail should actually show. Computed here so the browser
            # never has to reimplement the role rules to draw a menu.
            "pages": pages_for(self.role, self.page_grants),
            "actions": actions_for(self.role, self.action_grants),
        }


def normalize_branch(value: str | None) -> str:
    """Trim and collapse whitespace in a branch name.

    Payroll groups employees by this string, so "Mount  Road " and "Mount Road"
    must not become two branches in the filter. Case is left as typed — the
    people reading a payslip wrote it — and readers match case-insensitively.
    """
    return " ".join((value or "").split())


def on_attendance(employee) -> bool:
    """Whether this employee's attendance is tracked.

    An employee without CRM access is on payroll only: paid their monthly
    salary, with no check-ins, leave or attendance deductions.
    """
    return getattr(employee, "crm_access", True) is not False


def no_login_email(user_id: str) -> str:
    """The placeholder address of an employee without CRM access."""
    return f"no-login-{user_id}@staff.local"


def _deactivated_at(doc: dict) -> Optional[datetime]:
    """When a deactivated account was switched off; None for an active one.

    Accounts deactivated before the date was recorded fall back to their last
    edit, which for those is almost always the deactivation itself.
    """
    if doc.get("active") is not False:
        return None
    return doc.get("deactivated_at") or doc.get("updated_at")


def _activation_change(doc: dict, active: bool | None) -> tuple[dict, dict]:
    """The `$set` / `$unset` that keep `deactivated_at` in step with `active`.

    The date is written only when an active account is switched off, so saving
    an already-deactivated account again does not move it into a later month.
    """
    if active is None:
        return {}, {}
    if active:
        return {"active": True}, {"deactivated_at": ""}
    if doc.get("active") is False:
        return {"active": False}, {}
    return {"active": False, "deactivated_at": utcnow()}, {}


def _normalize(email: str) -> str:
    return (email or "").strip().lower()


def _email_fingerprint(email: str) -> str:
    return hashlib.sha256(_normalize(email).encode("utf-8")).hexdigest()


def ensure_user_deletion_indexes() -> None:
    from app.db.mongo import ensure_index

    ensure_index(
        get_db()[USER_DELETIONS_COLLECTION],
        [("email_fingerprint", ASCENDING)],
        "user_deletion_email_idx",
        unique=True,
    )


class UserRepository:
    """Repository for user accounts.

    The collection is resolved lazily on every access so that this class can be
    instantiated at import time (e.g. as a module-level singleton) without
    opening a MongoClient.  A ``_fixed_coll`` may be supplied by tests that
    want to inject a mock; callers that don't supply one always get the
    process-wide shared client.
    """

    def __init__(self, collection=None):
        # ``None`` means "resolve via get_db() on every call" — see ``_coll``.
        self._fixed_coll = collection

    @property
    def _coll(self):
        """Return the injected collection (tests) or the live one (production)."""
        if self._fixed_coll is not None:
            return self._fixed_coll
        return get_users_collection()

    def find_by_email(self, email: str) -> Optional[dict]:
        return self._coll.find_one({"email": _normalize(email)})

    def was_deleted_email(self, email: str) -> bool:
        return self._coll.database[USER_DELETIONS_COLLECTION].count_documents(
            {"email_fingerprint": _email_fingerprint(email)}, limit=1
        ) > 0

    def get(self, user_id: str) -> Optional[User]:
        doc = self._coll.find_one({"_id": user_id})
        return self._to_user(doc) if doc else None

    @staticmethod
    def _to_user(doc: dict) -> User:
        return User(
            id=doc["_id"],
            email=doc.get("email", ""),
            name=doc.get("name") or doc.get("email", "").split("@")[0].title(),
            role=doc.get("role", "admin"),
            staff_code=doc.get("staff_code") or (
                staff_code(doc["_id"]) if doc.get("role") == STAFF_ROLE else ""
            ),
            keywords=doc.get("keywords", []),
            phone=doc.get("phone") or "",
            branch=doc.get("branch") or "",
            profile_photo=doc.get("profile_photo") or "",
            active=doc.get("active", True),
            created_at=doc.get("created_at"),
            page_grants=doc.get("page_grants", []),
            action_grants=doc.get("action_grants", []),
            crm_access=doc.get("crm_access") is not False,
            deactivated_at=_deactivated_at(doc),
        )

    def authenticate(self, email: str, password: str) -> Optional[User]:
        """Return the user when the password matches, else None."""
        doc = self.find_by_email(email)
        if not doc:
            verify_password(password, hash_password("timing-equalizer"))
            return None
        if not verify_password(password, doc.get("password_hash", "")):
            return None
        if doc.get("crm_access") is False:
            return None
        # A deactivated account keeps its records but can no longer sign in.
        # Accounts from before the flag existed have no `active` field.
        if doc.get("active") is False:
            return None

        self._coll.update_one({"_id": doc["_id"]}, {"$set": {"last_login_at": utcnow()}})
        return self._to_user(doc)

    def create(
        self,
        email: str,
        password: str,
        name: str = "",
        role: str = "admin",
        page_grants: "list[str] | None" = None,
        action_grants: "list[str] | None" = None,
        phone: str = "",
        branch: str = "",
        crm_access: bool = True,
    ) -> User:
        user_id = uuid.uuid4().hex
        email = _normalize(email)
        if not crm_access:
            # Nobody signs in as this employee, but the unique email index still
            # needs a distinct value, and a random password locks the door.
            email = email or no_login_email(user_id)
            password = password or uuid.uuid4().hex
        if not email:
            raise ValueError("Email address is required.")
        if not password:
            raise ValueError("Password is required.")
        if self.find_by_email(email):
            raise ValueError(f"A user with email {email} already exists.")
        doc = {
            "_id": user_id,
            "email": email,
            "name": name or email.split("@")[0].title(),
            "role": role,
            "page_grants": [p for p in (page_grants or []) if p in PAGES],
            "action_grants": [
                action for action in (action_grants or []) if action in ACTION_PERMISSIONS
            ],
            "phone": (phone or "").strip(),
            "branch": normalize_branch(branch),
            # Stored explicitly: an account without the field would be filtered
            # out of every `active: True` query, and a staff member allocation
            # cannot see is a staff member who never receives work.
            "active": True,
            "keywords": [],
            "password_hash": hash_password(password),
            "crm_access": bool(crm_access),
            "created_at": utcnow(),
            "last_login_at": None,
        }
        if role in EMPLOYEE_ROLES:
            doc["staff_code"] = staff_code(user_id)
        self._coll.insert_one(doc)
        # An administrator explicitly creating this address is an intentional
        # restoration. Automatic startup seeding checks the tombstone first and
        # never reaches this method for a deleted seed account.
        self._coll.database[USER_DELETIONS_COLLECTION].delete_one(
            {"email_fingerprint": _email_fingerprint(email)}
        )
        log.info("Created user %s (%s)", email, role)
        return self._to_user(doc)

    def list_admins(self, include_inactive: bool = False) -> list[User]:
        """Every administrator, for events that fan out to all of them.

        Used by the notification service: an ingested candidate is news to the
        staff member it lands with *and* to whoever is running the sync, and the
        admin half needs a list of who those people are.

        Defaults to active accounts only — a deactivated admin cannot sign in,
        so writing a notification they will never read is just retention cost.
        """
        query: dict = {"role": ADMIN_ROLE}
        if not include_inactive:
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def list_staff(self, include_inactive: bool = True) -> list[User]:
        query: dict = {"role": STAFF_ROLE}
        if not include_inactive:
            # `$ne: False` rather than `== True`: accounts created before the
            # flag existed have no `active` field, and treating those as
            # deactivated would quietly empty the allocation pool.
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def list_managers(self, include_inactive: bool = False) -> list[User]:
        """Every branch manager, finance managers included."""
        query: dict = {"role": {"$in": list(MANAGER_ROLES)}}
        if not include_inactive:
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def list_finance_managers(self, include_inactive: bool = False) -> list[User]:
        """Who countersigns paid leave, LOP and Extra OT, across every branch."""
        query: dict = {"role": FINANCE_MANAGER_ROLE}
        if not include_inactive:
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def list_employees(self, include_inactive: bool = True) -> list[User]:
        """Staff and managers who participate in attendance and payroll."""
        query: dict = {"role": {"$in": list(EMPLOYEE_ROLES)}}
        if not include_inactive:
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def list_assignable_staff(self) -> list[User]:
        """The pool allocation draws from: active staff accounts, in join order.

        The balancer's single source of "who could this go to" — a deactivated
        account keeps the work it already holds but receives nothing new, and
        an employee without CRM access could never open what they were given.
        """
        staff = [user for user in self.list_staff(include_inactive=False) if user.crm_access]
        # Noorul is the finance manager, so his role is not `staff` and the query
        # above never returns him — yet he sits on the Singapore/Malaysia desk
        # and takes an equal share. Desk members are pooled whatever their role.
        in_pool = {user.id for user in staff}
        for user in self.list_employees(include_inactive=False):
            if (
                user.id not in in_pool
                and user.crm_access
                and user.email.strip().casefold() in CANDIDATE_OWNER_EMAILS
            ):
                staff.append(user)
        return staff

    def create_staff(
        self,
        email: str,
        password: str,
        name: str = "",
        keywords: list[str] = None,
        phone: str = "",
        branch: str = "",
    ) -> User:
        email = _normalize(email)
        if self.find_by_email(email):
            raise ValueError(f"A user with email {email} already exists.")
        user_id = uuid.uuid4().hex
        doc = {
            "_id": user_id,
            "staff_code": staff_code(user_id),
            "email": email,
            "name": name or email.split("@")[0].title(),
            "role": {"$in": [STAFF_ROLE, MANAGER_ROLE]},
            "keywords": keywords or [],
            "phone": (phone or "").strip(),
            "branch": normalize_branch(branch),
            "active": True,
            "password_hash": hash_password(password),
            "created_at": utcnow(),
            "last_login_at": None,
        }
        self._coll.insert_one(doc)
        self._coll.database[USER_DELETIONS_COLLECTION].delete_one(
            {"email_fingerprint": _email_fingerprint(email)}
        )
        log.info("Created staff user %s", email)
        return self._to_user(doc)

    def list_all(self, include_inactive: bool = True) -> list[User]:
        """Every account, admin and staff alike.

        `list_staff` and `list_admins` exist for allocation and notification,
        which each care about one role. User Management cares about people, and
        an admin who cannot see the other admins cannot see who else holds the
        keys.
        """
        query: dict = {}
        if not include_inactive:
            query["active"] = {"$ne": False}
        docs = list(self._coll.find(query).sort("created_at", ASCENDING))
        return [self._to_user(d) for d in docs]

    def update_user(
        self,
        user_id: str,
        *,
        email: str | None = None,
        name: str | None = None,
        role: str | None = None,
        active: bool | None = None,
        password: str | None = None,
        page_grants: list[str] | None = None,
        action_grants: list[str] | None = None,
        keywords: list[str] | None = None,
        phone: str | None = None,
        branch: str | None = None,
        crm_access: bool | None = None,
    ) -> User | None:
        """Edit any account, whatever its role.

        Only the fields passed are written. An omitted field is not "set to
        nothing" — an admin ticking one page must not blank the name, and a
        rename must not clear the permissions.
        """
        doc = self._coll.find_one({"_id": user_id})
        if not doc:
            return None

        updates: dict = {"updated_at": utcnow()}
        if email is not None:
            normalized_email = _normalize(email)
            if not normalized_email:
                raise ValueError("Email address is required.")
            existing = self._coll.find_one({"email": normalized_email, "_id": {"$ne": user_id}})
            if existing:
                raise ValueError(f"A user with email {normalized_email} already exists.")
            updates["email"] = normalized_email
        if name is not None:
            updates["name"] = name
        if role in ROLES:
            updates["role"] = role
            if role in EMPLOYEE_ROLES and not doc.get("staff_code"):
                updates["staff_code"] = staff_code(user_id)
        activation, unset = _activation_change(doc, active)
        updates.update(activation)
        if password:
            updates["password_hash"] = hash_password(password)
        if keywords is not None:
            updates["keywords"] = keywords
        # An empty string is a real edit here — it is how a number gets removed —
        # so the test is `is not None`, not truthiness.
        if phone is not None:
            updates["phone"] = phone.strip()
        if branch is not None:
            updates["branch"] = normalize_branch(branch)
        if crm_access is not None:
            updates["crm_access"] = crm_access
        if page_grants is not None:
            # Unknown ids are dropped rather than stored: a grant for a page
            # that does not exist is a permission nobody can use and a puzzle
            # for whoever reads the record later.
            updates["page_grants"] = [p for p in page_grants if p in PAGES]
        if action_grants is not None:
            updates["action_grants"] = [
                action for action in action_grants if action in ACTION_PERMISSIONS
            ]

        change: dict = {"$set": updates}
        if unset:
            change["$unset"] = unset
        try:
            self._coll.update_one({"_id": user_id}, change)
        except DuplicateKeyError as exc:
            # The unique email index also protects concurrent edits that pass
            # the friendly preflight lookup at the same time.
            if email is None:
                raise
            raise ValueError(f"A user with email {updates['email']} already exists.") from exc
        return self.get(user_id)

    def set_profile_photo(self, user_id: str, photo: str) -> User | None:
        """Store a small, browser-generated JPEG for the signed-in account."""
        result = self._coll.update_one(
            {"_id": user_id},
            {"$set": {"profile_photo": photo, "updated_at": utcnow()}},
        )
        return self.get(user_id) if result.matched_count else None

    def count_active_admins(self) -> int:
        """How many people can still administer the system.

        Read before an account is demoted or deactivated. A CRM with no active
        admin has no way back in through its own interface, and that is a
        database-surgery problem rather than a support call.
        """
        return self._coll.count_documents({"role": ADMIN_ROLE, "active": {"$ne": False}})

    def update_staff(
        self,
        staff_id: str,
        email: str | None = None,
        name: str | None = None,
        keywords: list[str] | None = None,
        active: bool | None = None,
        password: str | None = None,
        phone: str | None = None,
    ) -> User | None:
        doc = self._coll.find_one({"_id": staff_id, "role": STAFF_ROLE})
        if not doc:
            return None
        updates: dict = {"updated_at": utcnow()}
        if email is not None:
            normalized_email = _normalize(email)
            if not normalized_email:
                raise ValueError("Email address is required.")
            existing = self._coll.find_one({"email": normalized_email, "_id": {"$ne": staff_id}})
            if existing:
                raise ValueError(f"A user with email {normalized_email} already exists.")
            updates["email"] = normalized_email
        if name is not None:
            updates["name"] = name
        if keywords is not None:
            updates["keywords"] = keywords
        if phone is not None:
            updates["phone"] = phone.strip()
        activation, unset = _activation_change(doc, active)
        updates.update(activation)
        if password:
            updates["password_hash"] = hash_password(password)

        change: dict = {"$set": updates}
        if unset:
            change["$unset"] = unset
        self._coll.update_one({"_id": staff_id}, change)
        return self.get(staff_id)

    def delete_user(self, user_id: str, *, role: str | None = None) -> bool:
        """Hard-delete an account and invalidate its sessions immediately.

        A one-way email fingerprint prevents startup seeding from silently
        restoring a deleted configured/demo account. An admin can still restore
        it deliberately by creating the address again through User Management.
        """
        query: dict = {"_id": user_id}
        if role:
            query["role"] = role
        doc = self._coll.find_one(query)
        if not doc:
            return False

        tombstone = {
            "_id": user_id,
            "email_fingerprint": _email_fingerprint(doc.get("email", "")),
            "deleted_at": utcnow(),
        }
        deletions = self._coll.database[USER_DELETIONS_COLLECTION]
        deletions.replace_one({"_id": user_id}, tombstone, upsert=True)
        try:
            res = self._coll.delete_one(query)
        except Exception:
            deletions.delete_one({"_id": user_id})
            raise
        if not res.deleted_count:
            deletions.delete_one({"_id": user_id})
            return False

        # A deleted account has no notification feed. Removing these rows also
        # keeps user-specific data from surviving after the account is gone.
        self._coll.database["notifications"].delete_many({"user_id": user_id})
        return True

    def delete_staff(self, staff_id: str) -> bool:
        return self.delete_user(staff_id, role=STAFF_ROLE)

    def set_password(self, email: str, password: str) -> bool:
        res = self._coll.update_one(
            {"email": _normalize(email)},
            {"$set": {"password_hash": hash_password(password), "updated_at": utcnow()}},
        )
        return res.modified_count > 0

    def count(self) -> int:
        return self._coll.count_documents({})


def ensure_seed_user(email: str, password: str, name: str = "Administrator") -> None:
    """Create the first admin account if it does not exist yet.

    Create-only. It used to reset the password of an existing account on every
    start, which put a password changed in the CRM back to the configured one
    on the next restart. The demo admin is seeded separately, and only when
    demo mode is on (`ensure_demo_accounts`).
    """
    if not (email and password):
        return
    repo = UserRepository()
    was_deleted = getattr(repo, "was_deleted_email", lambda _email: False)
    if not repo.find_by_email(email) and not was_deleted(email):
        repo.create(email=email, password=password, name=name, role="admin")
        log.info("Seeded initial admin account: %s", email)


def ensure_demo_accounts(
    admin_email: str,
    admin_password: str,
) -> list[str]:
    """Create the admin account the login screen advertises, once.

    Creates, never overwrites: an operator who changes a demo password keeps
    that change across restarts. Staff accounts are created only by an admin;
    startup must never restore a staff member somebody deliberately removed.

    Returns the addresses actually created, so a boot log can say what it did.
    """
    repo = UserRepository()
    was_deleted = getattr(repo, "was_deleted_email", lambda _email: False)
    created: list[str] = []
    if (
        admin_email
        and admin_password
        and not repo.find_by_email(admin_email)
        and not was_deleted(admin_email)
    ):
        repo.create(
            email=admin_email,
            password=admin_password,
            name="Super Admin",
            role=ADMIN_ROLE,
        )
        created.append(admin_email)
        log.info("Seeded demo admin account: %s", admin_email)
    return created


def remove_legacy_demo_staff() -> str | None:
    """Remove the old auto-seeded Staff Reviewer account, once and for good.

    The email and generated names identify only the historical demo account.
    A real account that has been renamed or uses another address is untouched.
    Returns its id so startup can safely redistribute any unread assignments.
    """
    repo = UserRepository()
    existing = repo.find_by_email(LEGACY_DEMO_STAFF_EMAIL)
    if not existing:
        return None
    if existing.get("role") != STAFF_ROLE:
        return None
    if existing.get("name") not in {"Staff Reviewer", "Staff Member"}:
        return None
    staff_id = str(existing["_id"])
    if not repo.delete_staff(staff_id):
        return None
    log.info("Removed legacy demo staff account: %s", LEGACY_DEMO_STAFF_EMAIL)
    return staff_id


def ensure_user_indexes() -> None:
    from app.db.mongo import ensure_index

    coll = get_users_collection()
    # Existing staff receive the same stable code they would have received at
    # creation time. Admin accounts intentionally remain without one.
    for doc in coll.find(
        {
            "role": STAFF_ROLE,
            "$or": [
                {"staff_code": {"$exists": False}},
                {"staff_code": None},
                {"staff_code": ""},
            ],
        },
        {"_id": 1},
    ):
        coll.update_one(
            {"_id": doc["_id"]},
            {"$set": {"staff_code": staff_code(doc["_id"])}},
        )
    ensure_index(
        coll,
        [("staff_code", ASCENDING)],
        "staff_code_unique",
        unique=True,
        sparse=True,
    )
    # Sign-in reads by address, and two accounts on one address would make
    # authentication ambiguous.
    ensure_index(coll, [("email", ASCENDING)], "user_email_unique", unique=True)
    # The allocation pool: active staff, in join order. Read on every ingested
    # résumé, so it is not a rare query.
    ensure_index(coll, [("role", ASCENDING), ("active", ASCENDING)], "user_role_active_idx")


#: Accounts that take a share of new candidates whatever their role, by email:
#: Noorul (finance manager) and Bakkiyammal, both on the Singapore/Malaysia desk.
CANDIDATE_OWNER_EMAILS = frozenset({"noorul.adira@gmail.com", "bakkiammal.adira@gmail.com"})

#: The branch managers and the role each one holds: Rafi runs Mount Road;
#: Noorul runs Royapettah (the Singapore and Malaysia desk) and is also the
#: finance manager for both branches. Which staff each one approves is decided
#: by branch in `app.branches`, not here.
BRANCH_MANAGER_ACCOUNTS = (
    ({"email": "hr@findurjob.com", "name": {"$regex": "^rafi$", "$options": "i"}}, MANAGER_ROLE),
    ({"email": "noorul.adira@gmail.com"}, FINANCE_MANAGER_ROLE),
)


def ensure_rafi_manager() -> bool:
    """Keep the named branch-manager accounts at their manager roles."""
    coll = get_users_collection()
    modified = 0
    for account, role in BRANCH_MANAGER_ACCOUNTS:
        # Never demote an administrator, and never take the finance role away
        # from somebody who was given it in User Management.
        keep = [ADMIN_ROLE, role] if role == FINANCE_MANAGER_ROLE else [ADMIN_ROLE, FINANCE_MANAGER_ROLE, role]
        result = coll.update_one(
            {**account, "role": {"$nin": keep}},
            {
                "$set": {"role": role, "updated_at": utcnow()},
                "$pull": {"page_grants": "users"},
            },
        )
        modified += result.modified_count
    return bool(modified)
