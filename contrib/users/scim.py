"""SCIM 2.0 provisioning for the users plugin (RFC 7643, RFC 7644): a minimal endpoint that Okta and
Microsoft Entra ID can push users and group membership to (docs/sso.md).

  GET    /scim/v2/Users?filter=userName eq "ann@example.com"     list (filters: userName, externalId)
  GET    /scim/v2/Users/<id>
  POST   /scim/v2/Users                                          create
  PUT    /scim/v2/Users/<id>                                     replace (only `active` and `externalId` count)
  PATCH  /scim/v2/Users/<id>                                     `active` false ends every token and session;
                                                                 another userName is refused (400 mutability);
                                                                 a path may carry the schema (`<User URN>:active`);
                                                                 profile fields (name, emails, the enterprise
                                                                 extension…) are ignored; any other path is 400
  DELETE /scim/v2/Users/<id>
  GET    /scim/v2/Groups?filter=displayName eq "ki-dev"          list (filters: displayName, externalId)
  GET    /scim/v2/Groups/<id>
  POST   /scim/v2/Groups, PUT, PATCH (members add / remove / replace, displayName), DELETE
  GET    /scim/v2/ServiceProviderConfig, /scim/v2/ResourceTypes, /scim/v2/Schemas, /scim/v2/Schemas/<id>

Every request needs `Authorization: Bearer <KI_SCIM_TOKEN>`. Without KI_SCIM_TOKEN (or with one shorter
than 32 characters) the endpoint answers 404: it is off.

A group's display name goes through the same group map as the groups claim of a sign-in (KI_SSO_GROUPS,
KI_SSO_GROUPS_FILE): a change of membership changes the rights of the member at once. With SCIM on, the
SCIM groups are the truth for the rights, also at a sign-in; the groups claim of the ID token is then only
recorded. Without a group map, SCIM creates and disables people, and an admin gives the rights.

The groups live in the users store (users.json under "groups", or the row `users.groups` of state_kv in
Postgres) and change under the same lock as the users.
"""
from __future__ import annotations

import hmac
import json
import re
import time
import uuid

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
ENTERPRISE_SCHEMA = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
# User attributes this server does not keep: a PATCH of them is accepted and changes nothing (profile data;
# rights come only from the groups). Any other attribute it does not handle is refused with 400.
USER_IGNORED = {"name", "displayname", "nickname", "profileurl", "title", "usertype", "preferredlanguage",
                "locale", "timezone", "emails", "phonenumbers", "ims", "photos", "addresses", "roles",
                "entitlements", "x509certificates"}
ENTERPRISE_IGNORED = {"employeenumber", "costcenter", "organization", "division", "department", "manager"}
MEDIA = "application/scim+json"
PREFIX = "/scim/v2"
MIN_TOKEN = 32
MAX_COUNT = 200
_NS = uuid.UUID("5a1b0c3e-2f4d-4e6a-9b7c-8d9e0f1a2b3c")   # the ids of users made before SCIM: uuid5 of the name


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: str = ""):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _iso(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts or 0))


def user_id(name: str, rec: dict) -> str:
    return rec.get("scim_id") or str(uuid.uuid5(_NS, name))


def _active(value) -> bool:
    """`active` as Okta (true) and Entra (sometimes "False", a string) send it."""
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off")
    return bool(value)


_FILTER = re.compile(r'^\s*([A-Za-z.]+)\s+eq\s+"((?:[^"\\]|\\.)*)"\s*$', re.I)


def _filter(text: str, allowed: dict[str, str]) -> tuple[str, str] | None:
    """`attr eq "value"` -> (our field, value); the only filter form supported. None without a filter."""
    if not text:
        return None
    m = _FILTER.match(text)
    if not m or m.group(1).lower() not in allowed:
        raise ScimError(400, "only the filters " + ", ".join(f'{a} eq "…"' for a in allowed.values())
                        + " are supported", "invalidFilter")
    try:
        value = json.loads(f'"{m.group(2)}"')
    except ValueError:
        raise ScimError(400, "the filter value has a bad escape", "invalidFilter") from None
    return m.group(1).lower(), value


class Scim:
    """One request at a time against the Store of the plugin. `group_map` is sso.group_map's answer
    ({} = rights are not managed by groups); `rights_for` is sso.rights_for."""

    def __init__(self, store, group_map: dict, rights_for, base: str, check_name=None):
        self.s, self.map, self.rights_for, self.base = store, group_map, rights_for, base.rstrip("/")
        self.check_name = check_name or (lambda name: None)
        self.ended: set[str] = set()     # users whose tokens and sessions ended: the caller drops the sessions
        self.changed = False             # the caller forgets the cached verdicts

    # ------------------------------------------------------------------ resources
    def _user_doc(self, name: str, rec: dict) -> dict:
        uid = user_id(name, rec)
        doc = {"schemas": [USER_SCHEMA], "id": uid, "userName": name, "active": not rec.get("disabled"),
               "emails": [{"value": name, "primary": True, "type": "work"}] if "@" in name else [],
               "groups": [{"value": gid, "display": g.get("name", ""), "$ref": f"{self.base}{PREFIX}/Groups/{gid}"}
                          for gid, g in sorted(self.s._groups.items()) if name in (g.get("members") or [])],
               "meta": {"resourceType": "User", "created": _iso(rec.get("created")),
                        "location": f"{self.base}{PREFIX}/Users/{uid}"}}
        if rec.get("scim_external"):
            doc["externalId"] = rec["scim_external"]
        return doc

    def _group_doc(self, gid: str, g: dict) -> dict:
        users = self.s._users
        members = [{"value": user_id(n, users[n]), "display": n, "$ref": f"{self.base}{PREFIX}/Users/{user_id(n, users[n])}"}
                   for n in sorted(g.get("members") or []) if n in users]
        doc = {"schemas": [GROUP_SCHEMA], "id": gid, "displayName": g.get("name", ""), "members": members,
               "meta": {"resourceType": "Group", "created": _iso(g.get("created")),
                        "location": f"{self.base}{PREFIX}/Groups/{gid}"}}
        if g.get("external"):
            doc["externalId"] = g["external"]
        return doc

    def _find_user(self, uid: str) -> str:
        for name, rec in self.s._load().items():
            if user_id(name, rec) == uid:
                return name
        raise ScimError(404, "no such user")

    def _name_of_member(self, value) -> str | None:
        value = str(value or "")
        for name, rec in self.s._users.items():
            if user_id(name, rec) == value:
                return name
        return None

    def _group(self, gid: str) -> dict:
        self.s._load()
        g = self.s._groups.get(gid)
        if g is None:
            raise ScimError(404, "no such group")
        return g

    # ------------------------------------------------------------------ rights
    def recompute(self, name: str) -> None:
        """The rights of one user from the SCIM groups it is in (the caller holds the lock and saves)."""
        rec = self.s._users.get(name)
        if rec is None or not self.map:
            return
        groups = [g.get("name", "") for g in self.s._groups.values() if name in (g.get("members") or [])]
        rights = self.rights_for(groups, self.map)
        def state():
            return rec.get("projects"), rec.get("admin"), rec.get("source", True), rec.get("groups_denied")

        before = state()
        if rights is None:
            self.s._deny(rec)     # no projects, no admin, no source, and no grant from the git host
        else:
            self.s._grant(rec, rights, self.s._projects(rights["projects"]))
        if before != state():
            self.changed = True

    def _end(self, name: str, rec: dict) -> None:
        """Deactivated: every token ends at once; the caller ends the sessions."""
        rec["disabled"] = True
        rec["tokens"] = {}
        rec.pop("reset", None)
        rec.pop("invite", None)
        self.ended.add(name)
        self.changed = True

    # ------------------------------------------------------------------ users
    def list_users(self, query: dict) -> dict:
        f = _filter(query.get("filter", ""), {"username": "userName", "externalid": "externalId"})
        with self.s._lock:
            rows = sorted(self.s._load().items())
            if f and f[0] == "username":
                rows = [(n, r) for n, r in rows if n == f[1].strip().lower()]
            elif f:
                rows = [(n, r) for n, r in rows if r.get("scim_external") == f[1]]
            return self._page([self._user_doc(n, r) for n, r in rows], query)

    def _page(self, docs: list, query: dict) -> dict:
        try:
            start = max(1, int(query.get("startIndex") or 1))
            count = min(MAX_COUNT, max(0, int(query.get("count") or MAX_COUNT)))
        except ValueError:
            raise ScimError(400, "startIndex and count are numbers", "invalidValue") from None
        part = docs[start - 1:start - 1 + count]
        return {"schemas": [LIST_SCHEMA], "totalResults": len(docs), "startIndex": start,
                "itemsPerPage": len(part), "Resources": part}

    def get_user(self, uid: str) -> dict:
        with self.s._lock:
            name = self._find_user(uid)
            return self._user_doc(name, self.s._users[name])

    def create_user(self, body: dict) -> dict:
        name = str(body.get("userName", "")).strip().lower()
        if not name:
            raise ScimError(400, "userName is required", "invalidValue")
        why = self.check_name(name)
        if why:
            raise ScimError(400, why, "invalidValue")
        with self.s._changing():
            if name in self.s._load():
                raise ScimError(409, "a user with this userName exists", "uniqueness")
            try:
                self.s.add(name, [], key=False)
            except Exception as e:  # noqa: BLE001 — UserError of the store: a bad name
                raise ScimError(400, str(e), "invalidValue") from None
            rec = self.s._users[name]
            rec["scim_id"] = str(uuid.uuid4())
            if body.get("externalId"):
                rec["scim_external"] = str(body["externalId"])[:200]
            if "active" in body and not _active(body["active"]):
                self._end(name, rec)
            self.recompute(name)
            self.s._save()
            self.changed = True
            return self._user_doc(name, rec)

    def replace_user(self, uid: str, body: dict) -> dict:
        with self.s._changing():
            name = self._find_user(uid)
            if str(body.get("userName", name)).strip().lower() != name:
                raise ScimError(400, "userName cannot change here: delete the user and create it again",
                                "mutability")
            rec = self.s._users[name]
            self._set_active(name, rec, body.get("active", True))
            if body.get("externalId"):       # PUT replaces: a missing externalId removes it
                rec["scim_external"] = str(body["externalId"])[:200]
            else:
                rec.pop("scim_external", None)
            self.s._save()
            return self._user_doc(name, rec)

    def _set_active(self, name: str, rec: dict, value) -> None:
        if _active(value):
            if rec.get("disabled"):
                rec["disabled"] = False   # the tokens stay gone: the person signs in again
                self.changed = True
        elif not rec.get("disabled") or rec.get("tokens"):
            self._end(name, rec)

    def patch_user(self, uid: str, body: dict) -> dict:
        ops = _operations(body)
        with self.s._changing():
            name = self._find_user(uid)
            rec = self.s._users[name]
            for op, path, value in ops:
                if op not in ("add", "replace", "remove"):
                    raise ScimError(400, f"unknown op {op!r}", "invalidSyntax")
                if path is None:
                    if not isinstance(value, dict):
                        raise ScimError(400, "an operation without a path needs an object value", "invalidValue")
                    for k, v in value.items():
                        self._patch_user_attr(name, rec, op, str(k), v)
                else:
                    self._patch_user_attr(name, rec, op, str(path), value)
            self.s._save()
            return self._user_doc(name, rec)

    def _patch_user_attr(self, name: str, rec: dict, op: str, path: str, value) -> None:
        """One attribute of a user PATCH. A path may carry the schema (RFC 7644 3.10): `<User URN>:active`.
        A path this server cannot apply is refused: a 200 that changed nothing would tell the provider a
        deactivation took effect when it did not."""
        kind, attr = _split_path(path, USER_SCHEMA)
        # A scalar takes no subpath: `active.anything` is not `active` (it would deactivate the user).
        if kind == "core" and attr in ("active", "externalid", "username") \
                and _split_path(path, USER_SCHEMA, whole=True)[1].strip().lower() != attr:
            raise ScimError(400, f"the attribute {path[:80]!r} cannot be changed here", "invalidPath")
        if kind == "extension" and attr == "":       # the whole enterprise extension as one object
            if op == "remove" or (isinstance(value, dict)
                                  and all(str(k).lower() in ENTERPRISE_IGNORED for k in value)):
                return
        elif kind == "extension" and attr in ENTERPRISE_IGNORED:
            return
        elif kind == "core" and attr == "active":
            self._set_active(name, rec, False if op == "remove" else value)
            return
        elif kind == "core" and attr == "externalid":
            rec["scim_external"] = "" if op == "remove" else str(value or "")[:200]
            return
        elif kind == "core" and attr == "username":
            self._same_name(name, None if op == "remove" else value)
            return
        elif kind == "core" and attr in USER_IGNORED:
            return
        raise ScimError(400, f"the attribute {path[:80]!r} cannot be changed here", "invalidPath")

    @staticmethod
    def _same_name(name: str, value) -> None:
        """A PATCH of userName: the same name is fine, another one is refused like in PUT."""
        if str(value or "").strip().lower() != name:
            raise ScimError(400, "userName cannot change here: delete the user and create it again", "mutability")

    def delete_user(self, uid: str) -> None:
        with self.s._changing():
            name = self._find_user(uid)
            del self.s._users[name]
            for g in self.s._groups.values():
                if name in (g.get("members") or []):
                    g["members"] = [m for m in g["members"] if m != name]
            self.s._save()
            self.ended.add(name)
            self.changed = True

    # ------------------------------------------------------------------ groups
    def list_groups(self, query: dict) -> dict:
        f = _filter(query.get("filter", ""), {"displayname": "displayName", "externalid": "externalId"})
        with self.s._lock:
            self.s._load()
            rows = sorted(self.s._groups.items(), key=lambda kv: (kv[1].get("name", ""), kv[0]))
            if f and f[0] == "displayname":
                rows = [(gid, g) for gid, g in rows if g.get("name", "").casefold() == f[1].casefold()]
            elif f:
                rows = [(gid, g) for gid, g in rows if g.get("external") == f[1]]
            docs = [self._group_doc(gid, g) for gid, g in rows]
            if "members" in str(query.get("excludedAttributes", "")):
                for d in docs:
                    d.pop("members", None)
            return self._page(docs, query)

    def get_group(self, gid: str, query: dict | None = None) -> dict:
        with self.s._lock:
            doc = self._group_doc(gid, self._group(gid))
        if "members" in str((query or {}).get("excludedAttributes", "")):
            doc.pop("members", None)
        return doc

    def _members(self, value) -> list[str]:
        items = value if isinstance(value, list) else [value] if value else []
        out = []
        for m in items:
            name = self._name_of_member(m.get("value") if isinstance(m, dict) else m)
            if name is None:
                raise ScimError(400, "a member is not a user of this server", "invalidValue")
            out.append(name)
        return out

    def _set_members(self, g: dict, names: list[str]) -> None:
        before = set(g.get("members") or [])
        g["members"] = sorted(set(names))
        for name in before ^ set(g["members"]):
            self.recompute(name)

    def create_group(self, body: dict) -> dict:
        name = str(body.get("displayName", "")).strip()
        if not name:
            raise ScimError(400, "displayName is required", "invalidValue")
        with self.s._changing():
            self.s._load()
            name = name[:200]
            self._unique(name)
            gid = str(uuid.uuid4())
            g = {"name": name[:200], "members": [], "created": self.s.now()}
            if body.get("externalId"):
                g["external"] = str(body["externalId"])[:200]
            self.s._groups[gid] = g
            self._set_members(g, self._members(body.get("members")))
            self.s._save()
            self.changed = True
            return self._group_doc(gid, g)

    def replace_group(self, gid: str, body: dict) -> dict:
        with self.s._changing():
            g = self._group(gid)
            if body.get("displayName"):
                self._rename(g, str(body["displayName"]).strip())
            if body.get("externalId"):       # PUT replaces: a missing externalId removes it
                g["external"] = str(body["externalId"])[:200]
            else:
                g.pop("external", None)
            self._set_members(g, self._members(body.get("members")))
            self.s._save()
            self.changed = True
            return self._group_doc(gid, g)

    def _unique(self, name: str, own: dict | None = None) -> None:
        """displayName is unique, case ignored (the schema says so): 409 when another group has it."""
        if any(g is not own and g.get("name", "").casefold() == name.casefold() for g in self.s._groups.values()):
            raise ScimError(409, "a group with this displayName exists", "uniqueness")

    def _rename(self, g: dict, name: str) -> None:
        name = name[:200]
        if name and name != g.get("name"):
            self._unique(name, g)
            g["name"] = name
            for member in list(g.get("members") or []):
                self.recompute(member)

    def patch_group(self, gid: str, body: dict) -> dict | None:
        ops = _operations(body)
        with self.s._changing():
            g = self._group(gid)
            for op, path, value in ops:
                if op not in ("add", "replace", "remove"):
                    raise ScimError(400, f"unknown op {op!r}", "invalidSyntax")
                if path is not None:
                    kind, low = _split_path(str(path), GROUP_SCHEMA, whole=True)
                    if kind != "core":
                        raise ScimError(400, f"the attribute {str(path)[:80]!r} cannot be changed here",
                                        "invalidPath")
                one = re.match(r'^members\[\s*value\s+eq\s+"([^"]*)"\s*\]$', low if path is not None else "", re.I)
                if one:
                    if op != "remove":
                        raise ScimError(400, "a member filter works only with remove", "invalidPath")
                    name = self._name_of_member(one.group(1))
                    if name:
                        self._set_members(g, [m for m in g.get("members") or [] if m != name])
                elif path is not None and low.lower() == "members":
                    current = list(g.get("members") or [])
                    if op == "add":
                        self._set_members(g, current + self._members(value))
                    elif op == "replace":
                        self._set_members(g, self._members(value))
                    else:   # remove: the listed ones, or every member without a value
                        gone = set(self._members(value)) if value else set(current)
                        self._set_members(g, [m for m in current if m not in gone])
                elif path is not None and low.lower() == "displayname" and op != "remove":
                    self._rename(g, str(value or "").strip())
                elif path is not None and low.lower() == "externalid":
                    g["external"] = "" if op == "remove" else str(value or "")[:200]
                elif path is None and isinstance(value, dict):
                    keys = {}
                    for k, v in value.items():
                        kind, attr = _split_path(str(k), GROUP_SCHEMA, whole=True)
                        if kind != "core" or attr.strip().lower() not in ("displayname", "members", "externalid"):
                            raise ScimError(400, f"the attribute {str(k)[:80]!r} cannot be changed here",
                                            "invalidPath")
                        keys[attr.strip().lower()] = v
                    if keys.get("displayname"):
                        self._rename(g, str(keys["displayname"]).strip())
                    if "members" in keys:
                        members = self._members(keys["members"])
                        self._set_members(g, (list(g.get("members") or []) + members) if op == "add" else members)
                    if "externalid" in keys:
                        g["external"] = str(keys.get("externalid") or "")[:200]
                else:
                    raise ScimError(400, f"the attribute {str(path)[:80]!r} cannot be changed here", "invalidPath")
            self.s._save()
            self.changed = True
            return self._group_doc(gid, g)

    def delete_group(self, gid: str) -> None:
        with self.s._changing():
            g = self._group(gid)
            members = list(g.get("members") or [])
            del self.s._groups[gid]
            for name in members:
                self.recompute(name)
            self.s._save()
            self.changed = True


def _split_path(path: str, schema: str, whole: bool = False) -> tuple[str, str]:
    """A PATCH path or value key -> (kind, attribute). kind: "core" (the resource's own schema, with or
    without the URN in front), "extension" (the enterprise user extension) or "unknown" (another URN).
    The attribute is lower case and only its first name (`name.givenName` -> `name`), unless `whole`: then
    the rest of the path as given (a member filter keeps its value)."""
    p = path.strip()
    low = p.lower()
    ext = ENTERPRISE_SCHEMA.lower()
    if low == ext:
        return "extension", ""
    if low.startswith(ext + ":"):
        return "extension", re.split(r"[.\[]", low[len(ext) + 1:], maxsplit=1)[0]
    if low.startswith(schema.lower() + ":"):
        p = p[len(schema) + 1:]
    elif low.startswith("urn:"):
        return "unknown", low
    return "core", p if whole else re.split(r"[.\[]", p, maxsplit=1)[0].lower()


def _operations(body: dict) -> list[tuple[str, str | None, object]]:
    ops = body.get("Operations") if isinstance(body, dict) else None
    if not isinstance(ops, list) or not ops:
        raise ScimError(400, "a PATCH needs Operations", "invalidSyntax")
    out = []
    for op in ops:
        if not isinstance(op, dict):
            raise ScimError(400, "an operation is an object", "invalidSyntax")
        out.append((str(op.get("op", "")).lower(), op.get("path"), op.get("value")))
    return out


SERVICE_PROVIDER_CONFIG = {
    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
    "patch": {"supported": True}, "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
    "filter": {"supported": True, "maxResults": MAX_COUNT}, "changePassword": {"supported": False},
    "sort": {"supported": False}, "etag": {"supported": False},
    "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token",
                               "description": "Authorization: Bearer <KI_SCIM_TOKEN>"}]}

RESOURCE_TYPES = {"schemas": [LIST_SCHEMA], "totalResults": 2, "Resources": [
    {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": "User", "name": "User",
     "endpoint": "/Users", "schema": USER_SCHEMA},
    {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": "Group", "name": "Group",
     "endpoint": "/Groups", "schema": GROUP_SCHEMA}]}


def _attr(name: str, kind: str = "string", **over) -> dict:
    a = {"name": name, "type": kind, "multiValued": False, "required": False, "caseExact": False,
         "mutability": "readWrite", "returned": "default", "uniqueness": "none", "description": ""}
    a.update(over)
    return a


def _complex(name: str, subs: list, **over) -> dict:
    return _attr(name, "complex", multiValued=True, subAttributes=subs, **over)


# The attributes this endpoint keeps (RFC 7643 section 7): what a provider may read and write here.
SCHEMAS = {
    USER_SCHEMA: {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Schema"], "id": USER_SCHEMA, "name": "User",
                  "description": "A person of the knowledge base",
                  "attributes": [_attr("userName", required=True, uniqueness="server", mutability="immutable",
                                       description="The e-mail address of the person; it cannot change"),
                                 _attr("active", "boolean", description="false ends every token and session"),
                                 _attr("externalId", caseExact=True),
                                 _complex("emails", [_attr("value"), _attr("type"), _attr("primary", "boolean")],
                                          mutability="readOnly"),
                                 _complex("groups", [_attr("value", mutability="readOnly"),
                                                     _attr("display", mutability="readOnly")],
                                          mutability="readOnly")],
                  "meta": {"resourceType": "Schema", "location": f"{PREFIX}/Schemas/{USER_SCHEMA}"}},
    GROUP_SCHEMA: {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Schema"], "id": GROUP_SCHEMA, "name": "Group",
                   "description": "A group; its displayName goes through the group map",
                   "attributes": [_attr("displayName", required=True, uniqueness="server"),
                                  _attr("externalId", caseExact=True),
                                  _complex("members", [_attr("value", mutability="immutable"),
                                                       _attr("display", mutability="readOnly")])],
                   "meta": {"resourceType": "Schema", "location": f"{PREFIX}/Schemas/{GROUP_SCHEMA}"}},
}


def error(status: int, detail: str, scim_type: str = "") -> dict:
    doc = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type:
        doc["scimType"] = scim_type
    return doc


def authorized(header: str | None, token: str) -> bool:
    if not token or len(token) < MIN_TOKEN:
        return False
    scheme, _, value = str(header or "").partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(value.strip().encode(), token.encode())


def dispatch(scim: Scim, method: str, path: str, query: dict, body: bytes) -> tuple[int, dict | None]:
    """One SCIM request -> (status, JSON document or None for 204)."""
    rest = path[len(PREFIX):].strip("/")
    parts = rest.split("/") if rest else []
    try:
        doc = json.loads(body) if body else {}
    except ValueError:
        return 400, error(400, "the body is not JSON", "invalidSyntax")
    if method in ("POST", "PUT", "PATCH") and not isinstance(doc, dict):
        return 400, error(400, "the body is not a JSON object", "invalidSyntax")
    try:
        if parts == ["ServiceProviderConfig"] and method == "GET":
            return 200, SERVICE_PROVIDER_CONFIG
        if parts == ["ResourceTypes"] and method == "GET":
            return 200, RESOURCE_TYPES
        if parts[:1] == ["Schemas"] and method == "GET":
            if len(parts) == 1:
                return 200, {"schemas": [LIST_SCHEMA], "totalResults": len(SCHEMAS), "itemsPerPage": len(SCHEMAS),
                             "startIndex": 1, "Resources": list(SCHEMAS.values())}
            if len(parts) == 2 and parts[1] in SCHEMAS:
                return 200, SCHEMAS[parts[1]]
            return 404, error(404, "no such schema")
        if parts[:1] == ["Users"]:
            if len(parts) == 1:
                if method == "GET":
                    return 200, scim.list_users(query)
                if method == "POST":
                    return 201, scim.create_user(doc)
            elif len(parts) == 2:
                uid = parts[1]
                if method == "GET":
                    return 200, scim.get_user(uid)
                if method == "PUT":
                    return 200, scim.replace_user(uid, doc)
                if method == "PATCH":
                    return 200, scim.patch_user(uid, doc)
                if method == "DELETE":
                    scim.delete_user(uid)
                    return 204, None
        elif parts[:1] == ["Groups"]:
            if len(parts) == 1:
                if method == "GET":
                    return 200, scim.list_groups(query)
                if method == "POST":
                    return 201, scim.create_group(doc)
            elif len(parts) == 2:
                gid = parts[1]
                if method == "GET":
                    return 200, scim.get_group(gid, query)
                if method == "PUT":
                    return 200, scim.replace_group(gid, doc)
                if method == "PATCH":
                    return 200, scim.patch_group(gid, doc)
                if method == "DELETE":
                    scim.delete_group(gid)
                    return 204, None
        return 404, error(404, "not found")
    except ScimError as e:
        return e.status, error(e.status, e.detail, e.scim_type)
