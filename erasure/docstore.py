"""Document layer (MongoDB). Uses pymongo when MONGO_URI is set, otherwise an
in-memory stand-in with the same API.

Every document has a `text` field. Collections used: clinical_notes (source),
answer_cache and dept_summary (derived).
"""
import os
import re


class MemoryDocStore:
    kind = "memory"

    def __init__(self):
        self.c = {}
        self._n = 0

    def insert(self, col, doc):
        self._n += 1
        _id = f"{self._n:08x}"
        self.c.setdefault(col, {})[_id] = dict(doc)
        return _id

    def get(self, col, _id):
        return self.c.get(col, {}).get(_id)

    def delete(self, col, _id):
        return self.c.get(col, {}).pop(_id, None) is not None

    def find_text(self, needle):
        """All (collection, id) whose text contains `needle` (case-insensitive)."""
        # whole-word match: "Isha Nair" must NOT match inside "Nisha Nair"
        pat = re.compile(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", re.I)
        return [(col, i) for col, d in self.c.items() for i, doc in d.items()
                if pat.search(doc.get("text", ""))]

    def dump(self, col, limit=300):
        return [{"_id": i, "text": d.get("text", "")} for i, d in list(self.c.get(col, {}).items())[:limit]]

    def collections(self):
        return list(self.c.keys())

    def count(self, col=None):
        if col:
            return len(self.c.get(col, {}))
        return sum(len(d) for d in self.c.values())


class MongoDocStore:
    kind = "mongodb"
    _last = None    # each world drops the database, so the previous client is obsolete

    def __init__(self, uri, dbname=None):
        try:
            import pymongo
        except ImportError as e:
            raise RuntimeError("MONGO_URI is set but pymongo is not installed: "
                               "pip install pymongo") from e
        if MongoDocStore._last is not None:
            MongoDocStore._last.client.close()
        self.client = pymongo.MongoClient(uri, maxPoolSize=4)
        # database name from the URI path (mongodb://host:port/<name>), default erasure_demo
        dbname = dbname or self.client.get_default_database("erasure_demo").name
        MongoDocStore._last = self
        self.client.drop_database(dbname)  # fresh state per run
        self.db = self.client[dbname]
        # MONGO_BLOCK_COMPRESSOR=none|snappy|zstd sets WiredTiger block compression for the
        # collections (default: the server's, snappy); used by the storage-file experiment
        comp = os.getenv("MONGO_BLOCK_COMPRESSOR")
        if comp:
            for col in ("clinical_notes", "answer_cache", "dept_summary"):
                self.db.create_collection(col, storageEngine={
                    "wiredTiger": {"configString": f"block_compressor={comp}"}})

    def insert(self, col, doc):
        return str(self.db[col].insert_one(dict(doc)).inserted_id)

    def get(self, col, _id):
        from bson import ObjectId
        return self.db[col].find_one({"_id": ObjectId(_id)})

    def delete(self, col, _id):
        from bson import ObjectId
        return self.db[col].delete_one({"_id": ObjectId(_id)}).deleted_count == 1

    def find_text(self, needle):
        out = []
        q = {"text": {"$regex": r"(?<!\w)" + re.escape(needle) + r"(?!\w)", "$options": "i"}}
        for col in self.db.list_collection_names():
            out += [(col, str(d["_id"])) for d in self.db[col].find(q, {"_id": 1})]
        return out

    def dump(self, col, limit=300):
        return [{"_id": str(d["_id"]), "text": d.get("text", "")}
                for d in self.db[col].find({}).limit(limit)]

    def collections(self):
        return self.db.list_collection_names()

    def count(self, col=None):
        if col:
            return self.db[col].count_documents({})
        return sum(self.db[c].count_documents({}) for c in self.db.list_collection_names())


def make_docstore(local=False):
    uri = None if local else os.getenv("MONGO_URI")
    return MongoDocStore(uri) if uri else MemoryDocStore()
