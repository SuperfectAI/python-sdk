from typing import Any, Callable, Optional, Sequence, Union

from bson import ObjectId

from superfect import rpc
from superfect.context import ctx
from superfect.errors import Conflict, Invalid, NotFound

Id = Union[ObjectId, str]
Doc = dict
Sort = Sequence[Sequence[Any]]
MUTATE_ATTEMPTS = 5


class Collection:
    def __init__(self, resource: str):
        self.resource = resource

    def __repr__(self) -> str:
        return f"<superfect collection {self.resource}>"

    def find(self, where: Optional[dict] = None, sort: Optional[Sort] = None, limit: int = 30) -> list:
        return rpc.call("db.find", resource=self.resource, where=where or {}, sort=[list(pair) for pair in sort] if sort else None, limit=limit)

    def find_one(self, where: Optional[dict] = None, sort: Optional[Sort] = None) -> Optional[Doc]:
        found = self.find(where, sort, limit=1)
        return found[0] if found else None

    def count(self, where: Optional[dict] = None) -> int:
        return rpc.call("db.count", resource=self.resource, where=where or {})

    def get(self, id: Id) -> Optional[Doc]:
        return rpc.call("db.get", resource=self.resource, id=id)

    def insert(self, doc: Doc, owner: Optional[Id] = None) -> Doc:
        return rpc.call("db.insert", resource=self.resource, doc=doc, owner=owner)

    def update(self, id: Id, changes: Doc, if_match: Optional[str] = None) -> Doc:
        return rpc.call("db.update", resource=self.resource, id=id, changes=changes, if_match=if_match)

    def delete(self, id: Id, if_match: Optional[str] = None) -> bool:
        return rpc.call("db.delete", resource=self.resource, id=id, if_match=if_match)

    def mutate(self, id: Id, fn: Callable[[Doc], Optional[Doc]], attempts: int = MUTATE_ATTEMPTS) -> Doc:
        for _ in range(attempts):
            doc = self.get(id)
            if doc is None:
                raise NotFound("Not found", reason="not_found")
            changes = fn(doc)
            if not changes:
                return doc
            try:
                return self.update(id, changes, if_match=doc.get("_etag"))
            except Conflict as e:
                if e.reason != "changed":
                    raise
        raise Conflict("Too many people are changing this at once; try again", reason="busy")

    def insert_once(self, doc: Doc, key: Sequence[str], owner: Optional[Id] = None) -> tuple:
        try:
            return self.insert(doc, owner=owner), True
        except Conflict as e:
            details = e.details if isinstance(e.details, dict) else {}
            fields = details.get("fields")
            owner_field = details.get("owner_field")
            implied = {owner_field} if isinstance(owner_field, str) and owner_field in (fields or []) else set()
            if not isinstance(fields, list) or not fields or not set(fields) <= set(key) | implied:
                raise
            where = {name: doc.get(name) for name in key if name not in implied}
            if implied:
                who = owner if owner is not None else doc.get(owner_field) or ctx().viewer
                if who is None:
                    raise
                where[owner_field] = who
            existing = self.find_one(where)
            if existing is None:
                raise
            return existing, False

    def claim(self, id: Id, field: str, from_value: Any, to_value: Any, changes: Optional[Doc] = None) -> Optional[Doc]:
        own = (field, f"{field}_changed_at")
        clashing = sorted(key for key in (changes or {}) if any(key == name or key.startswith(name + ".") for name in own))
        if clashing:
            raise Invalid(f"claim can't also change {', '.join(clashing)}", reason="invalid")
        claimed = {}

        def take(doc: Doc) -> Optional[Doc]:
            claimed.clear()
            if doc.get(field) != from_value:
                return None
            claimed["ok"] = True
            return {field: to_value, **(changes or {})}

        result = self.mutate(id, take)
        return result if claimed else None


class Database:
    def __getattr__(self, resource: str) -> Collection:
        if resource.startswith("_"):
            raise AttributeError(resource)
        return Collection(resource)

    def __getitem__(self, resource: str) -> Collection:
        return Collection(resource)


db = Database()
