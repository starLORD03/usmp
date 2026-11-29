"""A small in-memory Google People API (contacts and labels) for tests, served via `responses`.

It behaves like Google where that matters to the connector: it adds ``metadata``,
``formattedType``, phone ``canonicalForm``, display names, one-line addresses and a default photo
to what it returns, pages results, honours ``personFields``/``readMask``, and keeps labels unique.
"""

import copy
import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import requests
import responses

API = "https://people.googleapis.com/v1"
PAGE = 7  # small pages so pagination is always exercised
SYSTEM = {
    "myContacts": "My Contacts",
    "starred": "Starred",
    "friends": "Friends",
    "family": "Family",
    "coworkers": "Coworkers",
}
_ADDRESS_PARTS = ("streetAddress", "extendedAddress", "poBox", "city", "region", "postalCode",
                  "country")  # fmt: skip


class FakePeople:
    def __init__(self) -> None:
        self.people: dict[str, dict[str, Any]] = {}
        self.groups: dict[str, dict[str, Any]] = {
            f"contactGroups/{k}": {
                "resourceName": f"contactGroups/{k}",
                "groupType": "SYSTEM_CONTACT_GROUP",
                "name": k,
                "formattedName": v,
            }
            for k, v in SYSTEM.items()
        }
        self.log: list[tuple[str, str]] = []
        self.fail_next: list[tuple[int, str] | tuple[int, str, dict[str, str]]] = []
        # (path suffix, status): carry out the next matching request, then answer with an error.
        self.lose_answers: list[tuple[str, int]] = []
        self.disabled = False  # the People API is not enabled in the Cloud project
        self._n = 0
        self.mock = responses.RequestsMock(assert_all_requests_are_fired=False)
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            self.mock.add_callback(
                method, re.compile(re.escape(API) + r".*"), callback=self._handle
            )

    # --- helpers for tests --------------------------------------------------------------------
    def session(self) -> requests.Session:
        return requests.Session()

    def add_person(self, person: dict[str, Any], groups: tuple[str, ...] | list[str] = ()) -> str:
        resource = self._next("people/c")
        stored = self._like_google({**copy.deepcopy(person), "resourceName": resource})
        stored["memberships"] = [
            {"contactGroupMembership": {"contactGroupResourceName": g}}
            for g in ["contactGroups/myContacts", *groups]
        ]
        self.people[resource] = stored
        return resource

    def add_label(self, name: str, **extra: Any) -> str:
        resource = self._next("contactGroups/g")
        self.groups[resource] = {
            "resourceName": resource,
            "groupType": "USER_CONTACT_GROUP",
            "name": name,
            "formattedName": name,
            **extra,
        }
        return resource

    def state(self) -> str:
        return json.dumps([self.people, self.groups], sort_keys=True)

    def members(self, group: str) -> list[str]:
        return sorted(r for r, p in self.people.items() if group in self.members_of(p))

    def __enter__(self) -> "FakePeople":
        self.mock.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.mock.stop()
        self.mock.reset()

    # --- Google's habits ----------------------------------------------------------------------
    def _next(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    def _like_google(self, person: dict[str, Any]) -> dict[str, Any]:
        self._n += 1
        person["etag"] = f"%E{self._n}"
        for name, entries in list(person.items()):
            if not isinstance(entries, list) or name in ("memberships", "photos"):
                continue
            for n, entry in enumerate(entries):
                entry["metadata"] = {"primary": n == 0, "source": {"type": "CONTACT"}}
                if "type" in entry:
                    entry["formattedType"] = str(entry["type"]).title()
                if name == "phoneNumbers":
                    entry["canonicalForm"] = re.sub(r"[^+0-9]", "", entry.get("value", ""))
                if name == "names":
                    parts = [entry.get(k) for k in ("givenName", "familyName") if entry.get(k)]
                    entry["displayName"] = entry.get("unstructuredName") or " ".join(parts)
                    entry["displayNameLastFirst"] = ", ".join(reversed(parts))
                if name == "genders" and entry.get("value"):
                    entry["formattedValue"] = str(entry["value"]).title()
                if name == "addresses" and any(entry.get(k) for k in _ADDRESS_PARTS):
                    entry["formattedValue"] = "\n".join(
                        str(entry[k]) for k in _ADDRESS_PARTS if entry.get(k)
                    )
        if not any(not p.get("default") for p in person.get("photos", [])):
            person["photos"] = [{"url": "https://lh3.example/default", "default": True}]
        return person

    @staticmethod
    def _only(person: dict[str, Any], fields: str | None) -> dict[str, Any]:
        wanted = set((fields or "").split(",")) | {"resourceName", "etag"}
        return {k: copy.deepcopy(v) for k, v in person.items() if k in wanted}

    def _group(self, group: dict[str, Any], fields: str | None, members: int = 0) -> dict[str, Any]:
        out = self._only(group, fields)
        out["resourceName"] = group["resourceName"]
        out.setdefault("groupType", group["groupType"])
        if group["groupType"] == "SYSTEM_CONTACT_GROUP":
            out["formattedName"] = group["formattedName"]
        found = self.members(group["resourceName"])
        if "memberCount" in (fields or "") and found:
            out["memberCount"] = len(found)
        if members:
            out["memberResourceNames"] = found[:members]
        return out

    @staticmethod
    def _page(items: list[Any], query: dict[str, list[str]], key: str) -> dict[str, Any]:
        start = int(query.get("pageToken", ["0"])[0])
        page: dict[str, Any] = {key: items[start : start + PAGE]}
        if start + PAGE < len(items):
            page["nextPageToken"] = str(start + PAGE)
        return page

    # --- request handling ---------------------------------------------------------------------
    def _handle(self, request: Any) -> tuple[int, dict[str, str], str]:
        url = urlparse(request.url)
        path = unquote(url.path.removeprefix("/v1"))
        query = parse_qs(url.query)
        body = json.loads(request.body) if request.body else None
        self.log.append((request.method, path))
        if self.disabled:
            text = json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED",
                                         "details": [{"reason": "SERVICE_DISABLED"}]}})  # fmt: skip
            return 403, {}, text
        if self.fail_next:
            status, text, *headers = self.fail_next.pop(0)
            return status, headers[0] if headers else {}, text
        status, answer = self._route(request.method, path, query, body)
        for n, (suffix, lost) in enumerate(self.lose_answers):
            if path.endswith(suffix) and request.method != "GET":
                del self.lose_answers[n]
                return lost, {}, "backend error"
        return status, {}, json.dumps(answer) if answer is not None else ""

    def _route(
        self, method: str, path: str, query: dict[str, list[str]], body: Any
    ) -> tuple[int, Any]:
        q = {k: v[0] for k, v in query.items()}
        if method == "GET" and path == "/people/me/connections":
            people = [self._only(p, q.get("personFields")) for _, p in sorted(self.people.items())]
            return 200, self._page(people, query, "connections")
        if method == "GET" and path == "/people:batchGet":
            names = query.get("resourceNames", [])
            if len(names) > 200:
                return 400, {"error": "too many"}
            responses_ = []
            for name in names:
                person = self.people.get(name)
                if person is None:
                    responses_.append({"requestedResourceName": name, "httpStatusCode": 404})
                else:
                    found = self._only(person, q.get("personFields"))
                    responses_.append(
                        {"requestedResourceName": name, "httpStatusCode": 200, "person": found}
                    )
            return 200, {"responses": responses_}
        if method == "POST" and path == "/people:batchCreateContacts":
            contacts = body["contacts"]
            if len(contacts) > 200:
                return 400, {"error": "too many"}
            created = []
            for contact in contacts:
                person = copy.deepcopy(contact["contactPerson"])
                if set(person) & {"fileAses", "skills", "photos", "metadata", "resourceName"}:
                    return 400, {"error": "a field that cannot be written"}
                for m in person.get("memberships", []):
                    group = self.groups.get(m["contactGroupMembership"]["contactGroupResourceName"])
                    writable = ("contactGroups/myContacts", "contactGroups/starred")
                    if (
                        group
                        and group["groupType"] == "SYSTEM_CONTACT_GROUP"
                        and (group["resourceName"] not in writable)
                    ):
                        return 400, {"error": "cannot add contacts to this system group"}
                resource = self._next("people/c")
                person["resourceName"] = resource
                person.setdefault(
                    "memberships",
                    [{"contactGroupMembership": {"contactGroupResourceName":
                                                 "contactGroups/myContacts"}}],
                )  # fmt: skip
                for m in person["memberships"]:
                    group = m["contactGroupMembership"]["contactGroupResourceName"]
                    if group not in self.groups:
                        return 400, {"error": f"no group {group}"}
                self.people[resource] = self._like_google(person)
                found = self._only(self.people[resource], body["readMask"])
                created.append({"httpStatusCode": 200, "person": found})
            return 200, {"createdPeople": created}
        if method == "POST" and path == "/people:batchDeleteContacts":
            names = body["resourceNames"]
            if any(n not in self.people for n in names):
                return 400, {"error": "not found"}
            for name in names:
                del self.people[name]
            return 200, {}
        if m := re.fullmatch(r"/(people/c\d+):updateContactPhoto", path):
            person = self.people.get(m[1])
            if person is None or method != "PATCH":
                return 404, {"error": "not found"}
            digest = hashlib.sha256(body["photoBytes"].encode()).hexdigest()[:12]
            person["photos"] = [{"url": f"https://lh3.example/{digest}=s100"}]
            self._like_google(person)
            return 200, {"person": self._only(person, body.get("personFields"))}
        if m := re.fullmatch(r"/(people/c\d+):updateContact", path):
            person = self.people.get(m[1])
            if person is None:
                return 404, {"error": "not found"}
            if body.get("etag") != person["etag"]:
                return 400, {"error": {"status": "FAILED_PRECONDITION"}}
            for name in q["updatePersonFields"].split(","):
                person[name] = copy.deepcopy(body.get(name, []))
            self._like_google(person)
            return 200, self._only(person, q.get("personFields"))
        if method == "GET" and (m := re.fullmatch(r"/(people/c\d+)", path)):
            person = self.people.get(m[1])
            if person is None:
                return 404, {"error": "not found"}
            return 200, self._only(person, q.get("personFields"))
        if method == "GET" and path == "/contactGroups":
            groups = [self._group(g, q.get("groupFields")) for _, g in sorted(self.groups.items())]
            return 200, self._page(groups, query, "contactGroups")
        if method == "POST" and path == "/contactGroups":
            group = body["contactGroup"]
            taken = [g["name"].casefold() for g in self.groups.values()
                     if g["groupType"] == "USER_CONTACT_GROUP"]  # fmt: skip
            if group["name"].casefold() in taken:
                return 409, {"error": {"status": "ALREADY_EXISTS"}}
            resource = self.add_label(group["name"], clientData=group.get("clientData", []))
            return 200, self._group(self.groups[resource], body.get("readGroupFields"))
        if m := re.fullmatch(r"/(contactGroups/\w+)/members:modify", path):
            if m[1] not in self.groups:
                return 404, {"error": "not found"}
            for name in body.get("resourceNamesToAdd", []):
                person = self.people.get(name)
                if person is not None and m[1] not in self.members_of(person):
                    person["memberships"].append(
                        {"contactGroupMembership": {"contactGroupResourceName": m[1]}}
                    )
            return 200, {}
        if m := re.fullmatch(r"/(contactGroups/\w+)", path):
            group = self.groups.get(m[1])
            if group is None:
                return 404, {"error": "not found"}
            if method == "DELETE":
                del self.groups[m[1]]
                for person in self.people.values():
                    person["memberships"] = [
                        x for x in person.get("memberships", [])
                        if x["contactGroupMembership"]["contactGroupResourceName"] != m[1]
                    ]  # fmt: skip
                return 200, {}
            return 200, self._group(group, q.get("groupFields"), int(q.get("maxMembers", "0")))
        return 404, {"error": f"no route for {method} {path}"}

    @staticmethod
    def members_of(person: dict[str, Any]) -> list[str]:
        return [
            m["contactGroupMembership"]["contactGroupResourceName"]
            for m in person.get("memberships", [])
        ]
