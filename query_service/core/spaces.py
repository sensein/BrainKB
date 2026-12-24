# -*- coding: utf-8 -*-
# -----------------------------------------------------------------------------
# DISCLAIMER: This software is provided "as is" without any warranty,
# express or implied, including but not limited to the warranties of
# merchantability, fitness for a particular purpose, and non-infringement.
# -----------------------------------------------------------------------------

# @Author  : Tek Raj Chhetri
# @Email   : tekraj@mit.edu
# @File    : spaces.py

"""
Spaces: owner-controlled containers of named graphs with private/public
visibility and team membership.

A space is a sovereign, IRI-addressable container (think Solid-style pod) that a
user or team owns. Named graphs belong to a space; ingestion into a graph is
allowed only for the owning space's owner/editors, while reads are allowed to
members always and to ANYONE (even anonymous) when the space is public.

Storage is hybrid (see SPACES_MODEL.md):
  * Postgres (spaces / space_members / space_graphs) is the enforcement source of
    truth — fast per-request authorization.
  * A best-effort RDF mirror in the spaces metadata graph makes space manifests
    portable/decentralizable and queryable via SPARQL.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from rdflib import Graph, Literal, Namespace, URIRef, RDF
from rdflib.namespace import DCTERMS

from core.database import get_db_connection
from core.graph_database_connection_manager import sparql_update_response
from core.provenance import agent_ref, BRAINKB, PROV

logger = logging.getLogger(__name__)

SPACES_METADATA_GRAPH = "https://brainkb.org/metadata/spaces/"
SPACE_BASE = "https://brainkb.org/space/"
SCHEMA = Namespace("https://schema.org/")

ROLES = ("owner", "editor", "viewer")
READ_ROLES = ("owner", "editor", "viewer")
WRITE_ROLES = ("owner", "editor")


def space_iri(slug: str) -> str:
    return f"{SPACE_BASE}{quote(str(slug), safe='')}"


# ---------------------------------------------------------------------------
# Postgres CRUD
# ---------------------------------------------------------------------------

async def create_space(slug: str, name: str, description: Optional[str], owner: str,
                       visibility: str = "private", space_type: str = "individual",
                       parent_space_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a space and register the owner as a member with role 'owner'. With
    ``parent_space_id`` it is a subspace: the parent's members get the same roles in
    it (see the ``space_effective_members`` view)."""
    if visibility not in ("private", "public"):
        raise ValueError("visibility must be 'private' or 'public'")
    if space_type not in ("individual", "team"):
        raise ValueError("space_type must be 'individual' or 'team'")
    space_id = uuid.uuid4().hex
    now = time.time()
    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO spaces (space_id, slug, name, description, owner, visibility, space_type,
                                    parent_space_id, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9)
                """,
                space_id, slug, name, description, owner, visibility, space_type, parent_space_id, now,
            )
            await conn.execute(
                """
                INSERT INTO space_members (space_id, member, role, added_at)
                VALUES ($1, $2, 'owner', $3)
                """,
                space_id, owner, now,
            )
    return await get_space(slug)


async def get_space(slug: str) -> Optional[Dict[str, Any]]:
    """A space by its slug, or by an old slug it had before a rename (the result
    then carries the current slug, and ``renamed_from`` the one asked for)."""
    async with get_db_connection() as conn:
        row = await conn.fetchrow("SELECT * FROM spaces WHERE slug = $1", slug)
        renamed_from = None
        if not row:
            row = await conn.fetchrow(
                "SELECT s.* FROM space_aliases a JOIN spaces s USING (space_id) WHERE a.old_slug = $1", slug)
            if not row:
                return None
            renamed_from = slug
        members = await conn.fetch(
            "SELECT member, role FROM space_members WHERE space_id = $1 ORDER BY role, member",
            row["space_id"],
        )
        graphs = await conn.fetch(
            "SELECT named_graph_iri FROM space_graphs WHERE space_id = $1 ORDER BY named_graph_iri",
            row["space_id"],
        )
        ancestors = await conn.fetch(
            """
            WITH RECURSIVE up(space_id, depth) AS (
                SELECT parent_space_id, 1 FROM spaces WHERE space_id = $1 AND parent_space_id IS NOT NULL
                UNION ALL
                SELECT s.parent_space_id, u.depth + 1 FROM up u JOIN spaces s ON s.space_id = u.space_id
                WHERE s.parent_space_id IS NOT NULL AND u.depth < 64
            )
            SELECT s.slug, s.name, s.visibility, u.depth FROM up u JOIN spaces s USING (space_id)
            ORDER BY u.depth DESC
            """,
            row["space_id"],
        )
        children = await conn.fetch(
            "SELECT slug, name, visibility FROM spaces WHERE parent_space_id = $1 ORDER BY name",
            row["space_id"],
        )
        inherited = await conn.fetch(
            """
            SELECT DISTINCT ON (e.member) e.member, e.role, h.slug AS inherited_from
            FROM space_effective_members e JOIN spaces h ON h.space_id = e.holder_id
            WHERE e.space_id = $1 AND NOT e.direct
              AND NOT EXISTS (SELECT 1 FROM space_members d WHERE d.space_id = $1 AND d.member = e.member)
            ORDER BY e.member, e.rank DESC, e.depth
            """,
            row["space_id"],
        )
        return {
            "space_id": row["space_id"],
            "slug": row["slug"],
            "name": row["name"],
            "description": row["description"],
            "owner": row["owner"],
            "visibility": row["visibility"],
            "space_type": row.get("space_type", "individual"),
            "iri": space_iri(row["slug"]),
            "members": [{"member": m["member"], "role": m["role"]} for m in members],
            "graphs": [g["named_graph_iri"] for g in graphs],
            "parent_space_id": row.get("parent_space_id"),
            # root first; the caller-facing endpoint drops the ones the caller can't see
            "ancestors": [{"slug": a["slug"], "name": a["name"], "visibility": a["visibility"]} for a in ancestors],
            "subspaces": [{"slug": c["slug"], "name": c["name"], "visibility": c["visibility"]} for c in children],
            "inherited_members": [{"member": m["member"], "role": m["role"], "inherited_from": m["inherited_from"]}
                                  for m in inherited],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            **({"renamed_from": renamed_from} if renamed_from else {}),
        }


async def canonical_slug(slug: str) -> str:
    """The current slug for ``slug``: itself, or what a renamed space is now called."""
    async with get_db_connection() as conn:
        now = await conn.fetchval(
            "SELECT s.slug FROM space_aliases a JOIN spaces s USING (space_id) WHERE a.old_slug = $1", slug)
    return now or slug


async def renamed_graph(named_graph_iri: str) -> Optional[str]:
    """The IRI a graph moved to when its space was renamed, or None. Accepts the IRI
    with or without its trailing slash."""
    variants = {named_graph_iri, named_graph_iri.rstrip("/"), named_graph_iri.rstrip("/") + "/"}
    async with get_db_connection() as conn:
        return await conn.fetchval(
            "SELECT new_iri FROM graph_aliases WHERE old_iri = ANY($1::text[]) LIMIT 1", list(variants))


def redact_people(space: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of a space manifest without owner/member emails, for callers who can
    read a public space but aren't its members (anonymous included)."""
    out = dict(space)
    out["owner"] = None
    out["members"] = []
    out["inherited_members"] = []
    return out


async def get_space_for_graph(named_graph_iri: str) -> Optional[Dict[str, Any]]:
    """Return the space that owns a named graph, or None if the graph is unmapped.
    An old IRI of a graph that moved in a space rename belongs to that space too, so
    it never falls back to the unmapped (legacy) rules."""
    async with get_db_connection() as conn:
        row = await conn.fetchrow(
            """
            SELECT s.* FROM spaces s
            JOIN space_graphs g ON g.space_id = s.space_id
            WHERE g.named_graph_iri = $1
            """,
            named_graph_iri,
        )
        if not row:
            row = await conn.fetchrow(
                "SELECT s.* FROM graph_aliases a JOIN spaces s USING (space_id) WHERE a.old_iri = $1",
                named_graph_iri,
            )
        if not row:
            return None
        return {
            "space_id": row["space_id"], "slug": row["slug"], "name": row["name"],
            "owner": row["owner"], "visibility": row["visibility"],
            "space_type": row.get("space_type", "individual"),
        }


async def hidden_graphs_for(member: Optional[str]) -> set:
    """
    Return the set of named-graph IRIs the caller must NOT see in listings: graphs
    belonging to a PRIVATE space the caller is not a member of. Public-space graphs
    and legacy (unmapped) graphs are never hidden. Anonymous callers (member=None)
    have every private-space graph hidden.
    """
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            """
            SELECT g.named_graph_iri
            FROM space_graphs g
            JOIN spaces s ON s.space_id = g.space_id
            WHERE s.visibility = 'private'
              AND NOT EXISTS (
                  SELECT 1 FROM space_effective_members m
                  WHERE m.space_id = s.space_id AND m.member = $1
              )
            """,
            member,
        )
        return {r["named_graph_iri"] for r in rows}


REGISTRY_GRAPH = "https://brainkb.org/metadata/named-graph"


async def readable_graphs_for(member: Optional[str]) -> List[str]:
    """The named graphs the caller may query: every registered graph except those of a
    PRIVATE space the caller is not a member of (the same rule as the graph listing).
    Graphs that are not registered, such as the metadata and provenance graphs, are not
    included. Raises RuntimeError if the registry cannot be read: without it there is no
    safe list."""
    from core.graph_database_connection_manager import fetch_data_gdb_async
    response = await fetch_data_gdb_async(
        f"SELECT DISTINCT ?graph WHERE {{ GRAPH <{REGISTRY_GRAPH}> {{ "
        f"?graph <http://purl.org/dc/terms/description> ?d }} }}")
    if not isinstance(response, dict) or response.get("status") != "success":
        raise RuntimeError("the graph registry could not be read")
    registered = [b["graph"]["value"] for b in response["message"]["results"]["bindings"]]
    hidden = await hidden_graphs_for(member)
    return sorted(g for g in registered if g not in hidden)


_ANCESTRY_ROLE_SQL = """
    WITH RECURSIVE up(space_id, depth) AS (
        SELECT $1::text, 0
        UNION ALL
        SELECT s.parent_space_id, u.depth + 1 FROM up u JOIN spaces s ON s.space_id = u.space_id
        WHERE s.parent_space_id IS NOT NULL AND u.depth < 64
    )
    SELECT m.role, u.space_id AS holder_id, u.depth
    FROM up u JOIN space_members m ON m.space_id = u.space_id AND m.member = $2
    ORDER BY CASE m.role WHEN 'owner' THEN 3 WHEN 'editor' THEN 2 ELSE 1 END DESC, u.depth
    LIMIT 1
"""


async def member_role(space_id: str, member: Optional[str]) -> Optional[str]:
    """The caller's effective role: the strongest role they hold on this space or on
    any space above it (a member of a space has the same role in its subspaces)."""
    detail = await member_role_detail(space_id, member)
    return detail[0] if detail else None


async def member_role_detail(space_id: str, member: Optional[str]) -> Optional[Tuple[str, bool]]:
    """(role, inherited) for the caller's effective role, or None."""
    if not member:
        return None
    async with get_db_connection() as conn:
        row = await conn.fetchrow(_ANCESTRY_ROLE_SQL, space_id, member)
    return (row["role"], row["depth"] > 0) if row else None


async def ancestor_ids(space_id: str) -> List[str]:
    """This space and every space above it, nearest first."""
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            """
            WITH RECURSIVE up(space_id, depth) AS (
                SELECT $1::text, 0
                UNION ALL
                SELECT s.parent_space_id, u.depth + 1 FROM up u JOIN spaces s ON s.space_id = u.space_id
                WHERE s.parent_space_id IS NOT NULL AND u.depth < 64
            )
            SELECT space_id FROM up ORDER BY depth
            """,
            space_id,
        )
    return [r["space_id"] for r in rows]


async def list_visible_spaces(member: Optional[str]) -> List[Dict[str, Any]]:
    """Spaces the caller may see, each annotated with THIS caller's permission:
      - your_role:  their space-membership role ('owner'|'editor'|'viewer') or None
      - is_owner:   whether they own the space
      - access:     how it is available to them — 'owner' | 'member' | 'public'
      - can_write:  whether their space role permits writing/ingest (owner/editor).
                    NOTE: an actual ingest ALSO requires the caller's global role to
                    grant the `ingest` capability and to pass any per-space access
                    rules — this flag reflects only the space-membership gate.
    Anonymous callers (member=None) see only public spaces (your_role None)."""
    async with get_db_connection() as conn:
        if member:
            rows = await conn.fetch(
                """
                SELECT s.space_id, s.parent_space_id, s.slug, s.name, s.description, s.owner,
                       s.visibility, s.space_type, s.created_at, m.role AS your_role,
                       (m.role IS NOT NULL AND NOT m.direct) AS role_inherited
                FROM spaces s
                LEFT JOIN LATERAL (
                    SELECT e.role, e.direct FROM space_effective_members e
                    WHERE e.space_id = s.space_id AND e.member = $1
                    ORDER BY e.rank DESC, e.depth LIMIT 1
                ) m ON TRUE
                WHERE s.visibility = 'public' OR m.role IS NOT NULL
                ORDER BY s.created_at DESC
                """,
                member,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT s.space_id, s.parent_space_id, s.slug, s.name, s.description, s.owner,
                       s.visibility, s.space_type, s.created_at, NULL::text AS your_role,
                       FALSE AS role_inherited
                FROM spaces s WHERE s.visibility = 'public'
                ORDER BY s.created_at DESC
                """,
            )
        out: List[Dict[str, Any]] = []
        # a subspace names its parent only when the caller can see the parent too
        visible_slug = {r["space_id"]: r["slug"] for r in rows}
        for r in rows:
            your_role = r["your_role"]
            is_owner = bool(member) and r["owner"] == member
            access = "owner" if is_owner else ("member" if your_role else "public")
            out.append({
                "slug": r["slug"], "name": r["name"], "description": r["description"],
                # Emails are personal data: only the space's own members see who
                # owns it. Public visibility opens the CONTENT, not the people.
                "owner": r["owner"] if your_role else None, "visibility": r["visibility"],
                "space_type": r["space_type"], "iri": space_iri(r["slug"]),
                "created_at": r["created_at"],
                "your_role": your_role,
                "role_inherited": bool(r["role_inherited"]),
                "parent_slug": visible_slug.get(r["parent_space_id"]),
                "is_owner": is_owner,
                "access": access,
                "can_write": your_role in ("owner", "editor"),
            })
        return out


async def all_space_slugs() -> List[str]:
    async with get_db_connection() as conn:
        rows = await conn.fetch("SELECT slug FROM spaces ORDER BY name")
    return [r["slug"] for r in rows]


async def bound_graphs() -> set:
    """Every named graph bound to some space."""
    async with get_db_connection() as conn:
        rows = await conn.fetch("SELECT named_graph_iri FROM space_graphs")
    return {r["named_graph_iri"] for r in rows}


async def graph_descriptions() -> Optional[Dict[str, str]]:
    """Registered graph IRI -> description, from the graph registry. None if the
    registry could not be read."""
    from core.graph_database_connection_manager import fetch_data_gdb_async
    res = await fetch_data_gdb_async(
        "PREFIX dcterms: <http://purl.org/dc/terms/> SELECT ?g (SAMPLE(?d) AS ?desc) WHERE { "
        "GRAPH <https://brainkb.org/metadata/named-graph> { ?g a <http://www.w3.org/ns/prov#Entity> "
        "OPTIONAL { ?g dcterms:description ?d } } } GROUP BY ?g")
    if res.get("status") != "success":
        return None
    rows = ((res.get("message") or {}).get("results") or {}).get("bindings") or []
    return {r["g"]["value"]: (r.get("desc") or {}).get("value", "") for r in rows if "g" in r}


async def add_member(space_id: str, member: str, role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    async with get_db_connection() as conn:
        await conn.execute(
            """
            INSERT INTO space_members (space_id, member, role, added_at)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (space_id, member) DO UPDATE SET role = EXCLUDED.role
            """,
            space_id, member, role, time.time(),
        )


async def remove_member(space_id: str, member: str) -> None:
    async with get_db_connection() as conn:
        await conn.execute(
            "DELETE FROM space_members WHERE space_id = $1 AND member = $2 AND role <> 'owner'",
            space_id, member,
        )


async def set_visibility(slug: str, visibility: str) -> List[str]:
    """Set a space's visibility. A public space makes everything under it public:
    making a space public also makes all its subspaces (any depth) public. Making one
    private changes only that space — under a private space each subspace keeps its
    own setting, so some can stay public. Returns the slugs that changed."""
    if visibility not in ("private", "public"):
        raise ValueError("visibility must be 'private' or 'public'")
    async with get_db_connection() as conn:
        if visibility == "public":
            rows = await conn.fetch(
                """
                WITH RECURSIVE down(space_id) AS (
                    SELECT space_id FROM spaces WHERE slug = $1
                    UNION SELECT s.space_id FROM spaces s JOIN down d ON s.parent_space_id = d.space_id
                )
                UPDATE spaces SET visibility = 'public', updated_at = $2
                WHERE space_id IN (SELECT space_id FROM down) AND visibility <> 'public'
                RETURNING slug
                """,
                slug, time.time(),
            )
        else:
            rows = await conn.fetch(
                "UPDATE spaces SET visibility = $1, updated_at = $2 WHERE slug = $3 AND visibility <> $1 RETURNING slug",
                visibility, time.time(), slug,
            )
    return [r["slug"] for r in rows]


async def update_details(slug: str, name: Optional[str] = None,
                         description: Optional[str] = None) -> bool:
    """Change a space's display name and/or description. The slug (and so the
    space's IRI) never changes. An empty description clears it. Returns whether
    anything changed."""
    sets, args = [], []
    if name is not None:
        args.append(name)
        sets.append(f"name = ${len(args)}")
    if description is not None:
        args.append(description or None)
        sets.append(f"description = ${len(args)}")
    if not sets:
        return False
    args.append(time.time())
    sets.append(f"updated_at = ${len(args)}")
    args.append(slug)
    async with get_db_connection() as conn:
        row = await conn.fetchrow(
            f"UPDATE spaces SET {', '.join(sets)} WHERE slug = ${len(args)} RETURNING slug", *args)
    return row is not None


# ---------------------------------------------------------------------------
# Renaming a space's slug (and the graphs named after it)
# ---------------------------------------------------------------------------

# BrainKB IRIs that carry the space slug as a path segment. A graph bound to the
# space whose IRI starts with one of these + the slug moves with a rename; graphs
# with any other IRI (e.g. an external one bound to the space) keep it.
SLUG_IRI_BASES = ("https://brainkb.org/graph/", "https://brainkb.org/synthscholar/", SPACE_BASE)


class SpaceRenameError(Exception):
    """A rename was refused (bad or taken slug, an occupied target graph) or the
    triplestore part failed. Nothing was changed."""

    def __init__(self, message: str, status: int = 409):
        self.status = status
        super().__init__(message)


def renamed_iri(iri: str, old_slug: str, new_slug: str) -> Optional[str]:
    """The IRI ``iri`` gets when its space's slug changes, or None if it doesn't
    carry the slug (it then stays as it is)."""
    o, n = quote(old_slug, safe=""), quote(new_slug, safe="")
    for base in SLUG_IRI_BASES:
        if iri == base + o:
            return base + n
        if iri.startswith(base + o + "/"):
            return base + n + iri[len(base + o):]
    return None


async def _graph_has_triples(iri: str) -> bool:
    from core.graph_database_connection_manager import fetch_data_gdb_async
    res = await fetch_data_gdb_async(f"ASK {{ GRAPH <{_safe_iri(iri)}> {{ ?s ?p ?o }} }}")
    if res.get("status") != "success":
        raise SpaceRenameError(f"could not check whether {iri} is in use: {res.get('message')}", 502)
    return bool((res.get("message") or {}).get("boolean"))


async def rename_space(space: Dict[str, Any], new_slug: str, renamed_by: str,
                       name: Optional[str] = None) -> Dict[str, Any]:
    """Give a space a new slug, moving every graph whose IRI is built from the old
    slug (``SLUG_IRI_BASES``) to the matching new IRI:

    * Postgres, in one transaction: the space's slug, its graph bindings, the search
      index, reserved graphs, SynthScholar reviews and files, and alias rows mapping
      the old slug and IRIs to the space (so old links keep resolving, an old IRI
      stays governed by this space, and nobody else can claim them);
    * the triplestore, in one SPARQL Update run before that transaction commits: each
      graph copied to its new IRI and the old one dropped, its registry entry moved,
      its ingestion history (``brainkb:targetGraph``) pointed at the new IRI as well
      (the old link is kept), and ``dcterms:replaces`` links from new to old;
    * afterwards: the space's RDF manifest re-mirrored and the rename recorded in
      the provenance graph.

    If the triplestore update fails the transaction is rolled back and nothing has
    changed. Raises SpaceRenameError when the rename is refused."""
    from core.provenance import build_space_rename_provenance, write_provenance, _now_iso
    old_slug = space["slug"]
    if new_slug == old_slug:
        return {"renamed": False, "slug": old_slug, "moved_graphs": []}
    started = _now_iso()
    moves = [(g, renamed_iri(g, old_slug, new_slug)) for g in space.get("graphs") or []]
    moves = [(_safe_iri(o), _safe_iri(n)) for o, n in moves if n]
    old_s_iri, new_s_iri = _safe_iri(space_iri(old_slug)), _safe_iri(space_iri(new_slug))

    async with get_db_connection() as conn:
        taken = await conn.fetchval("SELECT 1 FROM spaces WHERE slug = $1", new_slug)
        alias_of = await conn.fetchval("SELECT space_id FROM space_aliases WHERE old_slug = $1", new_slug)
        if taken or (alias_of and alias_of != space["space_id"]):
            raise SpaceRenameError(f"the slug '{new_slug}' is already in use")
        for _, n in moves:
            bound = await conn.fetchval("SELECT 1 FROM space_graphs WHERE named_graph_iri = $1", n)
            aliased = await conn.fetchval("SELECT space_id FROM graph_aliases WHERE old_iri = $1", n)
            if bound or (aliased and aliased != space["space_id"]):
                raise SpaceRenameError(f"the graph {n} already exists in BrainKB")
    for _, n in moves:
        if await _graph_has_triples(n):
            raise SpaceRenameError(f"the graph {n} already holds data; the space can't take that name")

    # one SPARQL Update: move each graph, its registry entry and its history links
    from core.provenance import PROVENANCE_GRAPH as prov_g
    reg = NAMED_GRAPH_REGISTRY
    ops = []
    for o, n in moves:
        ops.append(f"INSERT {{ GRAPH <{n}> {{ ?s ?p ?o }} }} WHERE {{ GRAPH <{o}> {{ ?s ?p ?o }} }}")
        ops.append(f"DROP SILENT GRAPH <{o}>")
        ops.append(f"INSERT {{ GRAPH <{reg}> {{ <{n}> ?p ?v }} }} WHERE {{ GRAPH <{reg}> {{ <{o}> ?p ?v }} }}")
        ops.append(f"DELETE WHERE {{ GRAPH <{reg}> {{ <{o}> ?p ?v }} }}")
        ops.append(f"INSERT DATA {{ GRAPH <{reg}> {{ <{n}> <{DCTERMS.replaces}> <{o}> }} }}")
        ops.append(f"INSERT {{ GRAPH <{prov_g}> {{ ?x <{BRAINKB.targetGraph}> <{n}> }} }} "
                   f"WHERE {{ GRAPH <{prov_g}> {{ ?x <{BRAINKB.targetGraph}> <{o}> }} }}")
    ops.append(f"DELETE WHERE {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ <{old_s_iri}> ?p ?v }} }}")
    ops.append(f"INSERT DATA {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ <{new_s_iri}> <{DCTERMS.replaces}> <{old_s_iri}> }} }}")

    now = time.time()
    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE spaces SET slug = $1, updated_at = $2 WHERE space_id = $3",
                               new_slug, now, space["space_id"])
            # a slug the space had before (renaming back) is its own again, not an alias
            await conn.execute("DELETE FROM space_aliases WHERE old_slug = $1", new_slug)
            await conn.execute(
                "INSERT INTO space_aliases (old_slug, space_id, renamed_at) VALUES ($1, $2, $3) "
                "ON CONFLICT (old_slug) DO UPDATE SET space_id = EXCLUDED.space_id, renamed_at = EXCLUDED.renamed_at",
                old_slug, space["space_id"], now)
            for o, n in moves:
                await conn.execute("UPDATE space_graphs SET named_graph_iri = $1 WHERE named_graph_iri = $2", n, o)
                await conn.execute("UPDATE graph_search_index SET named_graph_iri = $1 WHERE named_graph_iri = $2", n, o)
                await conn.execute("DELETE FROM graph_aliases WHERE old_iri = $1", n)
                await conn.execute("UPDATE graph_aliases SET new_iri = $1 WHERE new_iri = $2", n, o)   # earlier renames
                await conn.execute(
                    "INSERT INTO graph_aliases (old_iri, new_iri, space_id, renamed_at) VALUES ($1, $2, $3, $4) "
                    "ON CONFLICT (old_iri) DO UPDATE SET new_iri = EXCLUDED.new_iri, space_id = EXCLUDED.space_id, "
                    "renamed_at = EXCLUDED.renamed_at", o, n, space["space_id"], now)
            for row in await conn.fetch("SELECT id, iri FROM reserved_graphs WHERE space_id = $1", space["space_id"]):
                if (n := renamed_iri(row["iri"], old_slug, new_slug)):
                    await conn.execute("UPDATE reserved_graphs SET iri = $1 WHERE id = $2", n, row["id"])
            if await conn.fetchval("SELECT to_regclass('synthscholar_reviews') IS NOT NULL"):
                # rows are keyed by (space slug, review id) and the files reference them,
                # so copy each review under the new key, move its files, drop the old row
                for r in await conn.fetch("SELECT review_id, graph_iri FROM synthscholar_reviews WHERE space_slug = $1",
                                          old_slug):
                    new_g = renamed_iri(r["graph_iri"], old_slug, new_slug) or r["graph_iri"]
                    await conn.execute(
                        "UPDATE synthscholar_reviews SET graph_iri = graph_iri || ' (renaming)' "
                        "WHERE space_slug = $1 AND review_id = $2", old_slug, r["review_id"])
                    await conn.execute(
                        "INSERT INTO synthscholar_reviews (space_slug, review_id, graph_iri, title, owner_email, "
                        "imported_at, job_id, summary, detail, manifest) "
                        "SELECT $1, review_id, $3, title, owner_email, imported_at, job_id, summary, detail, manifest "
                        "FROM synthscholar_reviews WHERE space_slug = $2 AND review_id = $4",
                        new_slug, old_slug, new_g, r["review_id"])
                    await conn.execute("UPDATE synthscholar_files SET space_slug = $1 WHERE space_slug = $2 AND review_id = $3",
                                       new_slug, old_slug, r["review_id"])
                    await conn.execute("DELETE FROM synthscholar_reviews WHERE space_slug = $1 AND review_id = $2",
                                       old_slug, r["review_id"])
            if name is not None:
                await conn.execute("UPDATE spaces SET name = $1 WHERE space_id = $2", name, space["space_id"])
            try:
                await _sparql_update(" ;\n".join(ops))
            except SpaceDeletionError as e:      # _sparql_update's error type; roll back Postgres
                raise SpaceRenameError(f"the triplestore update failed, nothing was renamed: {e}", 502) from e

    renamed = await get_space(new_slug)
    await mirror_space_to_rdf(renamed)
    recorded = await write_provenance(build_space_rename_provenance(
        old_iri=old_s_iri, new_iri=new_s_iri, old_slug=old_slug, new_slug=new_slug,
        name=renamed["name"], agent_id=renamed_by, started_at=started, ended_at=_now_iso(), moved_graphs=moves))
    if not recorded:
        logger.warning("[spaces] space %s renamed to %s but the rename provenance was not written", old_slug, new_slug)
    return {"renamed": True, "slug": new_slug, "renamed_from": old_slug,
            "moved_graphs": [{"from": o, "to": n} for o, n in moves], "provenance_recorded": recorded}


def public_ancestor(space: Dict[str, Any]) -> Optional[str]:
    """The slug of the nearest public ancestor, if any (a space under it must be public)."""
    for a in reversed(space.get("ancestors") or []):
        if a.get("visibility") == "public":
            return a.get("slug")
    return None


class GraphAlreadyBound(Exception):
    """A named graph is already bound to a DIFFERENT space.

    named_graph_iri is globally UNIQUE in space_graphs, so a graph lives in exactly
    one space. Attaching one that another space already holds cannot succeed, and
    must not look like it did.
    """

    def __init__(self, named_graph_iri: str, slug: str):
        self.named_graph_iri = named_graph_iri
        self.slug = slug
        super().__init__(
            f"named graph '{named_graph_iri}' is already registered to space "
            f"'{slug}'; a graph can belong to only one space"
        )


async def attach_graph(space_id: str, named_graph_iri: str) -> bool:
    """Bind a named graph to a space.

    Returns True when newly attached, False when it was already attached to THIS
    space (idempotent re-registration). Raises GraphAlreadyBound when another space
    holds it — previously that case silently did nothing while the caller received
    a success response.
    """
    async with get_db_connection() as conn:
        # an old IRI of a graph that moved in a rename belongs to that space and can't be bound again
        renamed = await conn.fetchrow(
            "SELECT a.new_iri, s.slug FROM graph_aliases a JOIN spaces s USING (space_id) WHERE a.old_iri = $1",
            named_graph_iri)
        if renamed is not None:
            raise GraphAlreadyBound(named_graph_iri, renamed["slug"])
        row = await conn.fetchrow(
            """
            INSERT INTO space_graphs (space_id, named_graph_iri, added_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (named_graph_iri) DO NOTHING
            RETURNING id
            """,
            space_id, named_graph_iri, time.time(),
        )
        if row is None:
            # The insert was a no-op: the graph is already bound. Determine whether
            # it is bound HERE (fine) or to another space (a conflict we must
            # report). Crucially, do NOT touch the search index in the latter case:
            # search access-filtering keys off graph_search_index.space_id, so
            # repointing it would let this space's visibility/membership govern
            # another space's graph while space_graphs still says otherwise.
            owner = await conn.fetchrow(
                """
                SELECT s.space_id, s.slug FROM space_graphs g
                JOIN spaces s ON s.space_id = g.space_id
                WHERE g.named_graph_iri = $1
                """,
                named_graph_iri,
            )
            if owner is not None and owner["space_id"] != space_id:
                raise GraphAlreadyBound(named_graph_iri, owner["slug"])

        # Point any already-indexed rows for this graph at the space so search
        # access-filtering picks up the (new) workspace immediately. Done inline
        # (not via core.search) to avoid an import cycle. Only reached when the
        # graph genuinely belongs to this space.
        await conn.execute(
            "UPDATE graph_search_index SET space_id = $1 WHERE named_graph_iri = $2",
            space_id, named_graph_iri,
        )
        return row is not None


# ---------------------------------------------------------------------------
# Authorization (enforcement)
# ---------------------------------------------------------------------------

ACTIONS = ("read", "write", "manage")
RULE_SUBJECTS = ("global_role", "member", "space_role")
_SPACE_ROLE_RANK = {"viewer": 1, "editor": 2, "owner": 3}


async def add_access_rule(space_id: str, action: str, subject_type: str,
                          subject_value: str, created_by: str) -> None:
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {ACTIONS}")
    if subject_type not in RULE_SUBJECTS:
        raise ValueError(f"subject_type must be one of {RULE_SUBJECTS}")
    if subject_type == "space_role" and subject_value not in _SPACE_ROLE_RANK:
        raise ValueError("space_role subject_value must be viewer/editor/owner")
    async with get_db_connection() as conn:
        await conn.execute(
            """
            INSERT INTO space_access_rules (space_id, action, subject_type, subject_value, created_by, created_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (space_id, action, subject_type, subject_value) DO NOTHING
            """,
            space_id, action, subject_type, subject_value, created_by, time.time(),
        )


async def remove_access_rule(space_id: str, rule_id: int) -> None:
    async with get_db_connection() as conn:
        await conn.execute(
            "DELETE FROM space_access_rules WHERE id = $1 AND space_id = $2", rule_id, space_id
        )


async def list_access_rules(space_id: str, action: Optional[str] = None) -> List[Dict[str, Any]]:
    async with get_db_connection() as conn:
        if action:
            rows = await conn.fetch(
                "SELECT id, action, subject_type, subject_value FROM space_access_rules WHERE space_id=$1 AND action=$2 ORDER BY id",
                space_id, action)
        else:
            rows = await conn.fetch(
                "SELECT id, action, subject_type, subject_value FROM space_access_rules WHERE space_id=$1 ORDER BY action, id",
                space_id)
        return [dict(r) for r in rows]


async def matches_access_rule(space_id: str, action: str, email: Optional[str]) -> bool:
    """True iff the caller matches at least one access rule for (space, action).
    Pure rule match — no owner/admin bypass, no 'no rules' default."""
    from core import rbac
    rules = await list_access_rules(space_id, action)
    if not rules:
        return False
    roles = await rbac.active_roles(email)
    srole = await member_role(space_id, email)
    srank = _SPACE_ROLE_RANK.get(srole or "", 0)
    for r in rules:
        st, sv = r["subject_type"], r["subject_value"]
        if st == "global_role" and sv in roles:
            return True
        if st == "member" and email and sv == email:
            return True
        if st == "space_role" and srank >= _SPACE_ROLE_RANK.get(sv, 99):
            return True
    return False


async def space_action_permitted(space: Dict[str, Any], action: str, email: Optional[str]) -> bool:
    """
    Fine-grained per-space check for read/write. Returns True if the caller may do
    `action` in this space under the space's access rules.

    - Owner and global Admin/SuperAdmin always pass (no lockout).
    - No rules for the action -> True (the endpoint's normal capability / membership
      / visibility gates still apply separately).
    - Rules present -> caller must match at least one.
    """
    from core import rbac
    space_id = space["space_id"]
    if email and await member_role(space_id, email) == "owner":
        return True
    if await rbac.is_admin(email):
        return True
    if not await list_access_rules(space_id, action):
        return True
    return await matches_access_rule(space_id, action, email)


async def can_write_space(space: Dict[str, Any], email: Optional[str]) -> Tuple[bool, str]:
    """Whether ``email`` may WRITE (ingest) into ``space``. Write is GRANTED by any
    of:
      * global Admin/SuperAdmin,
      * owner/editor membership of the space,
      * a matching **write** access rule — by ``global_role`` (a group/role),
        ``member`` (an email), or ``space_role``.

    This is what lets an admin hand a whole group ingest access to a team space
    without adding every user as a member: add a write rule with
    ``subject_type=global_role`` (e.g. ``Lab Member``). The caller still needs the
    ``INGEST`` capability (a write-capable role) — enforced separately at the
    endpoint — so a read-only group can't ingest even with a write rule."""
    from core import rbac
    space_id = space["space_id"]
    if await rbac.is_admin(email):
        return True, "admin"
    role = await member_role(space_id, email)
    if role in WRITE_ROLES:
        return True, f"member ({role})"
    if await matches_access_rule(space_id, "write", email):
        return True, "space write access rule (group/role/member)"
    return False, ("requires owner/editor membership, or a space write access rule "
                   "granting your group/role write (ask an admin)")


async def authorize(named_graph_iri: str, member: Optional[str], need: str) -> Tuple[bool, str]:
    """
    Decide whether ``member`` (a user email, or None if anonymous) may read/write
    the given named graph, based on the owning space's visibility and membership.

    Backward-compat: a graph not mapped to any space is treated as legacy — access
    falls through to whatever scope check the endpoint already applied (returns
    allowed=True here). Only space-mapped graphs are governed by space ACL.
    """
    space = await get_space_for_graph(named_graph_iri)
    if space is None:
        return True, "legacy (unmapped) graph — governed by endpoint scope only"

    if need == "read":
        if space["visibility"] == "public":
            return True, "public space"
        role = await member_role(space["space_id"], member)
        if role in READ_ROLES:
            return True, f"member ({role})"
        return False, "private space — membership required"

    if need == "write":
        role = await member_role(space["space_id"], member)
        if role in WRITE_ROLES:
            return True, f"member ({role})"
        return False, "write requires owner/editor membership of the space"

    return False, f"unknown access mode: {need}"


# ---------------------------------------------------------------------------
# RDF mirror (best-effort, for portability / decentralization)
# ---------------------------------------------------------------------------

def _space_manifest_graph(space: Dict[str, Any]) -> Graph:
    g = Graph()
    g.bind("brainkb", BRAINKB)
    g.bind("prov", PROV)
    g.bind("dcterms", DCTERMS)
    g.bind("schema", SCHEMA)
    s = URIRef(space_iri(space["slug"]))
    g.add((s, RDF.type, BRAINKB.Space))
    g.add((s, BRAINKB.slug, Literal(space["slug"])))
    g.add((s, SCHEMA.name, Literal(space["name"])))
    if space.get("description"):
        g.add((s, DCTERMS.description, Literal(space["description"])))
    g.add((s, BRAINKB.visibility, Literal(space["visibility"])))
    g.add((s, BRAINKB.owner, agent_ref(space["owner"])))
    for m in space.get("members", []):
        pred = {"owner": BRAINKB.owner, "editor": BRAINKB.editor, "viewer": BRAINKB.viewer}[m["role"]]
        g.add((s, pred, agent_ref(m["member"])))
    for giri in space.get("graphs", []):
        g.add((s, BRAINKB.containsGraph, URIRef(giri)))
    if space.get("ancestors"):
        g.add((s, BRAINKB.parentSpace, URIRef(space_iri(space["ancestors"][-1]["slug"]))))
    return g


async def mirror_space_to_rdf(space: Dict[str, Any]) -> bool:
    """Upsert a space's manifest into the spaces metadata graph via SPARQL Update.
    Best-effort — a mirror failure never fails the enforcing Postgres operation."""
    try:
        s = space_iri(space["slug"])
        triples = _space_manifest_graph(space).serialize(format="nt")
        update = (
            f"DELETE {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ <{s}> ?p ?o }} }} "
            f"WHERE {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ <{s}> ?p ?o }} }} ; "
            f"INSERT DATA {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ {triples} }} }}"
        )
        resp = await sparql_update_response(update, timeout=60.0)
        if resp.status_code in (200, 204):
            return True
        logger.warning("[spaces] RDF mirror failed (HTTP %s): %s", resp.status_code, (resp.text or "")[:400])
        return False
    except Exception as e:
        logger.warning(f"[spaces] Error mirroring space to RDF: {e}", exc_info=True)
        return False


async def construct_space_graphs(space: Dict[str, Any]) -> str:
    """SPARQL CONSTRUCT returning all triples across the space's named graphs."""
    graphs = space.get("graphs", [])
    if not graphs:
        return "CONSTRUCT {} WHERE {}"
    unions = " UNION ".join(f"{{ GRAPH <{g}> {{ ?s ?p ?o }} }}" for g in graphs)
    return f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ {unions} }}"


# ---------------------------------------------------------------------------
# Deletion (SuperAdmin only — enforced at the endpoint)
# ---------------------------------------------------------------------------

NAMED_GRAPH_REGISTRY = "https://brainkb.org/metadata/named-graph"


async def descendant_slugs(space_id: str) -> List[str]:
    """Every space below this one, deepest first (the order they can be deleted in)."""
    async with get_db_connection() as conn:
        rows = await conn.fetch(
            """
            WITH RECURSIVE down(space_id, depth) AS (
                SELECT space_id, 1 FROM spaces WHERE parent_space_id = $1
                UNION ALL SELECT s.space_id, d.depth + 1 FROM spaces s JOIN down d ON s.parent_space_id = d.space_id
            )
            SELECT s.slug FROM down d JOIN spaces s USING (space_id) ORDER BY d.depth DESC, s.slug
            """,
            space_id,
        )
    return [r["slug"] for r in rows]


async def delete_space_tree(space: Dict[str, Any], deleted_by: str) -> Dict[str, Any]:
    """Delete a space and every subspace below it, deepest first, each completely
    (delete_space: its graphs and their ingestion history, registry entries, manifest,
    search entries, members, bindings, access rules; each deletion recorded in
    provenance). Stops at the first failure: what was deleted stays deleted and is
    reported, the rest is untouched, and a retry continues from there."""
    deleted: List[Dict[str, Any]] = []
    for slug in await descendant_slugs(space["space_id"]) + [space["slug"]]:
        current = await get_space(slug)
        if current is None:          # already gone (a retry, or a concurrent delete)
            continue
        try:
            deleted.append(await delete_space(current, deleted_by))
        except SpaceDeletionError as e:
            raise SpaceTreeDeletionError(slug, deleted, e) from e
    root = next((d for d in deleted if d["slug"] == space["slug"]), None) or {"deleted": True, "slug": space["slug"]}
    return {
        **root,
        "subspaces_deleted": [d["slug"] for d in deleted if d["slug"] != space["slug"]],
        "dropped_graphs": [g for d in deleted for g in d.get("dropped_graphs", [])],
        "dropped_delta_graphs": [g for d in deleted for g in d.get("dropped_delta_graphs", [])],
        "search_index_rows_removed": sum(d.get("search_index_rows_removed", 0) for d in deleted),
        "members_removed": sum(d.get("members_removed", 0) for d in deleted),
        "spaces": deleted,
    }


class SpaceTreeDeletionError(Exception):
    """Deleting one space of a tree failed; `deleted` lists those already removed."""

    def __init__(self, slug: str, deleted: List[Dict[str, Any]], cause: Exception):
        self.slug, self.deleted, self.cause = slug, deleted, cause
        super().__init__(f"deleting '{slug}' failed: {cause}")


class SpaceHasSubspaces(Exception):
    """A space with subspaces is not deleted: delete the subspaces first."""

    def __init__(self, slugs: List[str]):
        self.slugs = slugs
        super().__init__("space has subspaces; delete them first: " + ", ".join(slugs))


class SpaceDeletionError(Exception):
    """The triplestore part of a deletion failed; nothing in Postgres was touched,
    so the space is still listed and the deletion can be retried."""


def _safe_iri(iri: str) -> str:
    """IRIs are interpolated into SPARQL Update: refuse anything that could break out."""
    iri = str(iri)
    if not iri or any(c in iri for c in '<>"{}|\\^` \n\r\t'):
        raise SpaceDeletionError(f"refusing unsafe graph IRI: {iri!r}")
    return iri


async def _sparql_update(update: str) -> None:
    resp = await sparql_update_response(update, timeout=300.0)
    if resp.status_code not in (200, 204):
        raise SpaceDeletionError(f"SPARQL update failed (HTTP {resp.status_code}): {(resp.text or '')[:300]}")


async def delta_graphs_for(graph_iris: List[str]) -> List[str]:
    """Per-job delta graphs (copies of the triples each ingestion added) whose target
    is one of these graphs. Raises if the lookup fails: deleting a space while its
    deltas survive would leave its data in the store."""
    from core.graph_database_connection_manager import fetch_data_gdb_async
    from core.provenance import PROVENANCE_GRAPH
    if not graph_iris:
        return []
    values = " ".join(f"<{_safe_iri(g)}>" for g in graph_iris)
    query = (
        "PREFIX brainkb: <https://brainkb.org/vocab/> "
        f"SELECT DISTINCT ?delta WHERE {{ VALUES ?g {{ {values} }} "
        f"GRAPH <{PROVENANCE_GRAPH}> {{ ?x brainkb:targetGraph ?g ; brainkb:deltaGraph ?delta }} }}"
    )
    res = await fetch_data_gdb_async(query)
    if res.get("status") != "success":
        raise SpaceDeletionError(f"could not look up the space's delta graphs: {res.get('message')}")
    rows = ((res.get("message") or {}).get("results") or {}).get("bindings") or []
    return sorted({r["delta"]["value"] for r in rows if "delta" in r})


async def delete_space(space: Dict[str, Any], deleted_by: str) -> Dict[str, Any]:
    """Delete a space completely, triplestore first, then Postgres:

    1. drop its data graphs and their ingestion delta graphs, remove each graph's
       registry entry and the space's RDF manifest (one SPARQL Update);
    2. only if that succeeded, delete the Postgres rows (members, graph bindings and
       access rules cascade) and the search index entries;
    3. record the deletion in the provenance graph (prov:invalidated), which is kept.

    A failure in step 1 raises SpaceDeletionError with nothing deleted in Postgres, so
    the space stays visible and the call can be retried (DROP SILENT is idempotent)."""
    from core.provenance import build_space_deletion_provenance, write_provenance, _now_iso
    if space.get("subspaces"):       # delete_space_tree removes those first
        raise SpaceHasSubspaces([c["slug"] for c in space["subspaces"]])
    started = _now_iso()
    graphs = [_safe_iri(g) for g in space.get("graphs") or []]
    deltas = [_safe_iri(d) for d in await delta_graphs_for(graphs)]
    s_iri = _safe_iri(space["iri"])
    ops = [f"DROP SILENT GRAPH <{g}>" for g in graphs + deltas]
    ops += [f"DELETE WHERE {{ GRAPH <{NAMED_GRAPH_REGISTRY}> {{ <{g}> ?p ?o }} }}" for g in graphs]
    ops.append(f"DELETE WHERE {{ GRAPH <{SPACES_METADATA_GRAPH}> {{ <{s_iri}> ?p ?o }} }}")
    await _sparql_update(" ;\n".join(ops))

    async with get_db_connection() as conn:
        async with conn.transaction():
            n_index = await conn.fetchval(
                "WITH d AS (DELETE FROM graph_search_index "
                "WHERE named_graph_iri = ANY($1::text[]) OR space_id = $2 RETURNING 1) "
                "SELECT count(*) FROM d",
                graphs, space["space_id"],
            )
            await conn.execute("DELETE FROM spaces WHERE space_id = $1", space["space_id"])

    ended = _now_iso()
    recorded = await write_provenance(build_space_deletion_provenance(
        space=space, agent_id=deleted_by, started_at=started, ended_at=ended,
        dropped_graphs=graphs, dropped_delta_graphs=deltas))
    if not recorded:
        logger.warning("[spaces] space %s deleted but its deletion provenance was not written", space["slug"])
    return {
        "deleted": True,
        "slug": space["slug"],
        "name": space.get("name"),
        "dropped_graphs": graphs,
        "dropped_delta_graphs": deltas,
        "search_index_rows_removed": int(n_index or 0),
        "members_removed": len(space.get("members") or []),
        "deleted_by": deleted_by,
        "deleted_at": ended,
        "provenance_recorded": recorded,
    }
