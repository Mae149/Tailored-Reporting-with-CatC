#!/usr/bin/env python3
"""Site UUID <-> human-readable name resolver for Catalyst Center 2.3.7.x.
Loads the full site list once, then answers name/hierarchy/parent lookups
from memory. Falls back to a single GET /site/{id} for unknown UUIDs."""
import csv
import logging
import re

log = logging.getLogger("catc-report")

PAGE_LIMIT = 500
MAX_SITES = 20000
DEBUG = False

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                     r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# (endpoint, hierarchy-field candidates). /sites is newer; /site is legacy.
SITE_ENDPOINTS = (
    ("/dna/intent/api/v1/sites", ("nameHierarchy", "siteNameHierarchy")),
    ("/dna/intent/api/v1/site", ("siteNameHierarchy", "groupNameHierarchy")),
)
_SINGLE_HIER_KEYS = ("siteNameHierarchy", "nameHierarchy", "groupNameHierarchy")


def is_uuid(v):
    return bool(v) and bool(UUID_RE.fullmatch(str(v).strip()))


class SiteResolver:
    def __init__(self, client):
        self.c = client
        self.by_id = {}        # uuid -> {"name", "hierarchy", "parent_id"}
        self._misses = set()   # UUIDs confirmed not to be sites
        self.source = None

    # ───────────── loading ─────────────
    def load(self):
        for path, hier_keys in SITE_ENDPOINTS:
            rows = self._fetch_all(path)
            if rows:
                if DEBUG:
                    log.info("%s keys: %s", path, sorted(rows[0].keys()))
                self._ingest(rows, hier_keys)
                self.source = path
                break
        self._fill_missing_hierarchy()
        log.info("Site map: %d site(s) loaded from %s",
                 len(self.by_id), self.source or "nowhere")
        return self

    def _fetch_all(self, path):
        rows, seen, offset = [], set(), 1
        while len(rows) < MAX_SITES:
            try:
                # retries=1 so an unsupported endpoint fails fast
                data = self.c.get(path, params={"offset": offset, "limit": PAGE_LIMIT},
                                  retries=1)
            except Exception as e:
                log.debug("%s at offset %d failed: %s", path, offset, e)
                break
            batch = data.get("response", []) if isinstance(data, dict) else []
            if not batch:
                break
            new = [s for s in batch if s.get("id") and s["id"] not in seen]
            seen.update(s["id"] for s in new)
            rows.extend(new)
            if len(batch) < PAGE_LIMIT or not new:
                break
            offset += PAGE_LIMIT
        return rows

    def _ingest(self, rows, hier_keys):
        for s in rows:
            sid = s.get("id")
            if not sid:
                continue
            hier = next((s.get(k) for k in hier_keys if s.get(k)), None)
            if hier and UUID_RE.search(str(hier)):
                hier = None                     # UUID path, rebuild from parents
            name = s.get("name") or (str(hier).rsplit("/", 1)[-1] if hier else None)
            self.by_id[sid] = {"name": name, "hierarchy": hier,
                               "parent_id": s.get("parentId")}

    def _build_path(self, sid):
        parts, seen = [], set()
        while sid and sid in self.by_id and sid not in seen:
            seen.add(sid)
            parts.append(self.by_id[sid]["name"] or sid)
            sid = self.by_id[sid]["parent_id"]
        return "/".join(reversed(parts)) or None

    def _fill_missing_hierarchy(self):
        for sid, e in self.by_id.items():
            if not e["hierarchy"]:
                e["hierarchy"] = self._build_path(sid)

    def _lookup_one(self, sid):
        """Single-site fallback for UUIDs not in the bulk list."""
        if sid in self._misses:
            return None
        try:
            info = self.c.get(f"/dna/intent/api/v1/site/{sid}", retries=1).get("response", {})
            if isinstance(info, list):
                info = info[0] if info else {}
        except Exception as e:
            log.debug("single site lookup failed for %s: %s", sid, e)
            info = {}
        if not info:
            self._misses.add(sid)
            return None
        info.setdefault("id", sid)
        self._ingest([info], _SINGLE_HIER_KEYS)
        entry = self.by_id.get(sid)
        if entry and not entry["hierarchy"]:
            entry["hierarchy"] = self._build_path(sid)
        return entry

    # ───────────── lookups ─────────────
    def name(self, value, default=None):
        """UUID -> name. A value that's already a name passes through untouched."""
        if not value:
            return default
        v = str(value).strip()
        if v in self.by_id:
            return self.by_id[v]["name"] or v
        if is_uuid(v):
            hit = self._lookup_one(v)
            return (hit or {}).get("name") or default or v
        return v

    def hierarchy(self, site_id, default=""):
        entry = self.by_id.get(site_id)
        if entry is None and is_uuid(site_id):
            entry = self._lookup_one(site_id)
        return (entry or {}).get("hierarchy") or default

    def parent_id(self, site_id):
        return (self.by_id.get(site_id) or {}).get("parent_id")

    def humanize(self, text):
        """Replace every site UUID in a string (incl. 'uuid/uuid/uuid' paths)."""
        if not text:
            return text
        return UUID_RE.sub(lambda m: self.name(m.group(0)), str(text))

    def as_site_list(self):
        """Same shape as the main script's get_all_sites() output."""
        return [{"id": sid, "name": e["name"] or sid, "hierarchy": e["hierarchy"] or ""}
                for sid, e in self.by_id.items()]

    # ───────────── the grid ─────────────
    def export_csv(self, out_path="site_map.csv"):
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["Site UUID", "Site Name", "Hierarchy",
                        "Parent UUID", "Parent Name"])
            for sid, e in sorted(self.by_id.items(),
                                 key=lambda kv: kv[1]["hierarchy"] or ""):
                pid = e["parent_id"]
                w.writerow([sid, e["name"], e["hierarchy"], pid or "",
                            (self.by_id.get(pid) or {}).get("name", "") if pid else ""])
        log.info("Site map written: %s (%d site(s))", out_path, len(self.by_id))