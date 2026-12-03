"""Build and inspect a validated per-service candidate and alias snapshot."""
from collections import Counter
from dataclasses import dataclass
import re
import unicodedata

from ..errors import ServiceError
from . import revisions


def tokens(value):
    if not isinstance(value, str) or len(value) > 300:
        raise ValueError("Use text of at most 300 characters")
    text = unicodedata.normalize("NFKC", value).casefold()
    return tuple(re.findall(r"[^\W_]+", text))


def label(value):
    words = tokens(value)
    if not words:
        raise ValueError("Display labels must contain letters or numbers")
    return value.strip()


@dataclass(frozen=True)
class Candidate:
    key: str
    title: str
    locale: str
    begin: int
    end: int
    facets: dict

    @classmethod
    def parse(cls, data, validate):
        begin = revisions.number(data["begin"])
        end = revisions.number(data["end"], begin + 1)
        locale = data.get("locale", "und")
        if not isinstance(locale, str) or not re.fullmatch(r"[a-z]{2,3}(?:-[A-Z]{2})?", locale):
            raise ValueError("Use an ISO-style locale code")
        return cls(revisions.identifier(data["id"]), label(data["title"]), locale,
                   begin, end, validate(data["facets"]))

    def body(self):
        return {"id": self.key, "title": self.title, "locale": self.locale,
                "begin": self.begin, "end": self.end, "facets": self.facets}


def candidate_map(rows, validate):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        raise ValueError("Provide one to one hundred named candidates")
    found = {}
    for data in rows:
        item = Candidate.parse(data, validate)
        if item.key in found:
            raise ValueError(f"Duplicate candidate {item.key}")
        found[item.key] = item.body()
    return found


def alias_map(raw):
    if not isinstance(raw, dict) or len(raw) > 50:
        raise ValueError("Provide a small alias map")
    aliases = {}
    for origin, destination in raw.items():
        source = " ".join(tokens(origin))
        target = " ".join(tokens(destination))
        if not source or not target or len(source.split()) > 4 or source == target or source in aliases:
            raise ValueError("An alias must be unique and contain a meaningful replacement")
        aliases[source] = target
    for target in aliases.values():
        if target in aliases:
            raise ValueError("An alias cannot point to another alias")
    return aliases


def stage(db, data, validate):
    content = {"candidates": candidate_map(data["candidates"], validate),
               "aliases": alias_map(data.get("aliases", {}))}
    return revisions.stage(db, "catalog", data["key"], content)


def release(db, data):
    return revisions.promote(db, "catalog", data["key"], data["revision"],
                             data["generation"], data["reason"])


def expand(query, aliases):
    words = tokens(query)
    expanded = []
    start = 0
    while start < len(words):
        for size in range(min(4, len(words)-start), 0, -1):
            choice = " ".join(words[start:start+size])
            if choice in aliases:
                expanded.extend(aliases[choice].split())
                start += size
                break
        else:
            expanded.append(words[start])
            start += 1
    return tuple(expanded)


def qualified(snapshot, when, locale=None):
    if locale is not None:
        revisions.identifier(locale)
    return [candidate for candidate in snapshot.content["candidates"].values()
            if candidate["begin"] <= when < candidate["end"]
            and (locale is None or candidate["locale"] in (locale, "und"))]


def browse(db, data):
    snapshot = revisions.load(db, "catalog", data["key"], data.get("revision"))
    when = revisions.number(data["time"])
    rows = qualified(snapshot, when, data.get("locale"))
    counts = Counter(item["locale"] for item in rows)
    return {"source": snapshot.reference(), "active": sorted(item["id"] for item in rows),
            "by_locale": dict(counts), "alias_count": len(snapshot.content["aliases"])}


def compare(db, data):
    old = revisions.load(db, "catalog", data["key"], data["old"]).content
    new = revisions.load(db, "catalog", data["key"], data["new"]).content
    left = old["candidates"]
    right = new["candidates"]
    return {"added": sorted(right.keys() - left.keys()),
            "removed": sorted(left.keys() - right.keys()),
            "revised": sorted(k for k in left.keys() & right.keys() if left[k] != right[k]),
            "aliases_changed": old["aliases"] != new["aliases"]}


def require_features(data, sizes):
    if not isinstance(data, dict) or set(data) != set(sizes):
        raise ValueError("Candidate feature names do not match the catalog schema")
    return {key: revisions.number(data[key], *bounds) for key, bounds in sizes.items()}


def suggest(db, data):
    snapshot = revisions.load(db, "catalog", data["key"])
    when = revisions.number(data["time"])
    query = tokens(data["prefix"])
    if len(query) != 1:
        raise ValueError("Pass a single incomplete token")
    prefix = query[0]
    counts = Counter(word for row in qualified(snapshot, when, data.get("locale"))
                     for word in set(tokens(row["title"])) if word.startswith(prefix))
    return {"prefix": prefix, "source": snapshot.reference(),
            "suggestions": [{"term": word, "count": counts[word]}
                            for word in sorted(counts, key=lambda word: (-counts[word], word))[:10]]}
