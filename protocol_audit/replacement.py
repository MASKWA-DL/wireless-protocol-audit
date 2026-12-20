"""Bounded two-list cache with ghost keys and protection for the last item of each role."""

from dataclasses import asdict, dataclass, field
import json

ROLES = ("review", "repair")
DEFAULTS = {"experience": 100, "rule": 20}


def fairness(rates):
    """Jain's index is undefined when no role has any hits."""
    squares = sum(x*x for x in rates)
    return sum(rates)**2 / (len(rates)*squares) if squares else None


@dataclass
class Cache:
    capacity: int
    target: int = -1
    recent: list = field(default_factory=list)
    frequent: list = field(default_factory=list)
    cold_recent: list = field(default_factory=list)
    cold_frequent: list = field(default_factory=list)
    owners: dict = field(default_factory=dict)
    requests: dict = field(default_factory=dict)
    hits: dict = field(default_factory=dict)
    evictions: int = 0
    protect: bool = True

    def __post_init__(self):
        if self.capacity < 1:
            raise ValueError("Capacity must be positive.")
        if self.target < 0:
            self.target = self.capacity // 2

    @property
    def active(self):
        return self.recent + self.frequent

    def forget(self, key):
        for queue in (self.recent, self.frequent, self.cold_recent, self.cold_frequent):
            if key in queue:
                queue.remove(key)
        self.owners.pop(key, None)

    def _evict(self, frequent_return=False, incoming=None):
        prefer_recent = len(self.recent) > self.target or (frequent_return and len(self.recent) == self.target)
        order = self.active if prefer_recent else self.frequent + self.recent
        # Soft floor. A scan by one role should not flush the other role's only resident.
        keep = set()
        if self.protect and self.capacity >= 2:
            for role in ROLES:
                owned = [k for k in order if role in self.owners.get(k, [])]
                if len(owned) == 1 and incoming != role:
                    keep.update(owned)
        victim = next((k for k in order if k not in keep), order[0])
        ghost = self.cold_recent if victim in self.recent else self.cold_frequent
        self.forget(victim)
        ghost.append(victim)
        self.evictions += 1
        self._trim()
        return victim

    def _trim(self):
        while len(self.cold_recent) + len(self.cold_frequent) > self.capacity:
            max((self.cold_recent, self.cold_frequent), key=len).pop(0)

    def resize(self, capacity):
        if type(capacity) is not int or not 1 <= capacity <= 10000:
            raise ValueError("Capacity must be between 1 and 10000.")
        self.target = round(self.target * capacity / self.capacity)
        self.capacity = capacity
        victims = []
        while len(self.active) > capacity:
            victims.append(self._evict())
        self._trim()
        return victims

    def access(self, key, role=None):
        """role=None admits a new item without simulating an agent request."""
        if role is not None and role not in ROLES:
            raise ValueError("Unknown memory role.")
        hit = key in self.active
        if role:
            self.requests[role] = self.requests.get(role, 0) + 1
            self.hits[role] = self.hits.get(role, 0) + int(hit)
        if hit and not role:
            return True, None
        b1, b2 = self.cold_recent, self.cold_frequent
        in_b1, in_b2 = key in b1, key in b2
        if in_b1:
            self.target = min(self.capacity, self.target + max(1, len(b2)//len(b1)))
        if in_b2:
            self.target = max(0, self.target - max(1, len(b1)//len(b2)))
        owners = self.owners.get(key, [])
        self.forget(key)
        victim = self._evict(in_b2, role) if len(self.active) >= self.capacity else None
        queue = self.frequent if hit or in_b1 or in_b2 else self.recent
        queue.append(key)
        if role and role not in owners:
            owners.append(role)
        self.owners[key] = owners
        return hit, victim

    def summary(self):
        rates = {role: self.hits.get(role, 0)/n for role, n in self.requests.items() if n}
        return {"capacity": self.capacity, "active": len(self.active), "recent": len(self.recent),
                "frequent": len(self.frequent), "recent_target": self.target,
                "ghost_keys": len(self.cold_recent)+len(self.cold_frequent),
                "requests": self.requests, "hits": self.hits, "hit_rates": rates,
                "jain": fairness(list(rates.values())) if len(rates) == 2 else None,
                "evictions": self.evictions}


def load_cache(db, layer):
    default = DEFAULTS[layer]
    row = db.execute("SELECT state FROM memory_state WHERE layer=?", (layer,)).fetchone()
    return Cache(**json.loads(row[0])) if row else Cache(default)


def save_cache(db, layer, cache):
    db.execute("INSERT OR REPLACE INTO memory_state VALUES (?,?)", (layer, json.dumps(asdict(cache))))


def log_event(db, layer, key, event, role=None):
    db.execute("INSERT INTO replacement_history(layer, item, event, role) VALUES (?,?,?,?)",
               (layer, key, event, role))


def admit(db, layer, key, role=None):
    cache = load_cache(db, layer)
    hit, victim = cache.access(key, role)
    if victim:
        log_event(db, layer, victim, "evict")
    if not hit:
        log_event(db, layer, key, "admit" if role is None else "reload", role)
    save_cache(db, layer, cache)
    return hit
