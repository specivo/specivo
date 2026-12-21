"""The SQL of the dataset generator, one statement list per step.

Every row is made by ``INSERT ... SELECT`` over ``generate_series`` inside the
database, never through the ORM, and loads through the triggers of the schema
(search vectors, the current wiki version, the audit ``issue_ids``, the AI
usage deltas, the chunk embedding project). Randomness comes from
``bench_gen.r(i, salt)``, a hash of the row number and the seed, so a dataset
depends on the seed, the scale and the anchor day only: not on the plan the
server picks, nor on the order rows are written in.

The templates are filled with :func:`fill`, which accepts integers and floats
only, so no value from outside ends up in the SQL text.
"""

from __future__ import annotations

import re

_PLACEHOLDER = re.compile(r"\{([a-z_0-9]+)\}")


def fill(template: str, params: dict[str, int | float]) -> str:
    """*template* with each ``{name}`` replaced by the number ``params[name]``."""

    def value(match: re.Match[str]) -> str:
        item = params[match.group(1)]
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise TypeError(f"only numbers go into the generator SQL, not {item!r}")
        return repr(item)

    return _PLACEHOLDER.sub(value, template)


# ---------------------------------------------------------------------------
# Helpers: deterministic randomness and text
# ---------------------------------------------------------------------------

HELPERS = [
    "CREATE SCHEMA IF NOT EXISTS bench_gen",
    "CREATE TABLE IF NOT EXISTS bench_gen.meta (key text PRIMARY KEY, value jsonb NOT NULL)",
    "CREATE TABLE IF NOT EXISTS bench_gen.vocab (words text[] NOT NULL)",
    # A uniform number in [0, 1) from the row number and a salt: the same for the same seed, whatever the plan.
    """CREATE OR REPLACE FUNCTION bench_gen.r(i bigint, salt int) RETURNS float8
       LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
       $$ SELECT (hashint8extended(i, {seed}::bigint * 1000003 + salt) & 2147483647)::float8 / 2147483648.0 $$""",
    # 1..n, uniform.
    """CREATE OR REPLACE FUNCTION bench_gen.pick(i bigint, salt int, n bigint) RETURNS bigint
       LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT floor(bench_gen.r(i, salt) * n)::bigint + 1 $$""",
    # 1..n, skewed to the low numbers: P(1) is about n^(-1/3) (12.6% of the rows for n = 500).
    """CREATE OR REPLACE FUNCTION bench_gen.skew(i bigint, salt int, n bigint) RETURNS bigint
       LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
       $$ SELECT LEAST(n, floor(power(bench_gen.r(i, salt), 3) * n)::bigint + 1) $$""",
    # A word rank drawn log-uniformly (Zipf-like): rank k has probability ln((k+1)/k) / ln(V+1).
    """CREATE OR REPLACE FUNCTION bench_gen.zipf(i bigint, salt int) RETURNS int
       LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
       $$ SELECT LEAST({vocab}, floor(exp(bench_gen.r(i, salt) * ln({vocab} + 1)))::int) $$""",
    """CREATE OR REPLACE FUNCTION bench_gen.words(i bigint, salt int, n int) RETURNS text
       LANGUAGE sql STABLE PARALLEL SAFE AS
       $$ SELECT string_agg(v.words[bench_gen.zipf(i, salt * 1000 + k)], ' ' ORDER BY k)
          FROM bench_gen.vocab v, generate_series(1, n) k $$""",
    # A point in time in the last *days* days before the anchor.
    """CREATE OR REPLACE FUNCTION bench_gen.ago(i bigint, salt int, days int) RETURNS timestamptz
       LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
       $$ SELECT to_timestamp({anchor}) - make_interval(secs => bench_gen.r(i, salt) * days * 86400) $$""",
]

DROP_HELPERS = [
    "DROP FUNCTION IF EXISTS bench_gen.ago(bigint, int, int)",
    "DROP FUNCTION IF EXISTS bench_gen.words(bigint, int, int)",
    "DROP FUNCTION IF EXISTS bench_gen.zipf(bigint, int)",
    "DROP FUNCTION IF EXISTS bench_gen.skew(bigint, int, bigint)",
    "DROP FUNCTION IF EXISTS bench_gen.pick(bigint, int, bigint)",
    "DROP FUNCTION IF EXISTS bench_gen.r(bigint, int)",
    "DROP TABLE IF EXISTS bench_gen.vocab",
    "DROP TABLE IF EXISTS bench_gen.ids",
]

# ---------------------------------------------------------------------------
# People, roles, projects, members
# ---------------------------------------------------------------------------

PEOPLE = [
    # People: the first {admins} are administrators; one in ten reads in Thai, in Bangkok time.
    """INSERT INTO users (id, login, email, password_hash, display_name, language, timezone, status,
                          is_admin, email_verified_at, created_at, updated_at)
       SELECT {user_base} + g, 'user' || g, 'user' || g || '@example.test', :password_hash,
              'Person ' || g,
              CASE WHEN bench_gen.r(g, 1) < 0.1 THEN 'th' ELSE 'en' END,
              CASE WHEN bench_gen.r(g, 1) < 0.1 THEN 'Asia/Bangkok' ELSE 'UTC' END,
              'active', g <= {admins}, to_timestamp({anchor}) - interval '3 years',
              to_timestamp({anchor}) - interval '3 years', to_timestamp({anchor}) - interval '3 years'
       FROM generate_series(1, {people}) g""",
    # Agents: service accounts, each working for a person. The first three work for the readers.
    """INSERT INTO users (id, login, email, display_name, language, timezone, status, is_service_account,
                          works_for_id, created_at, updated_at)
       SELECT {agent_base} + a, 'agent' || a, 'agent' || a || '@example.test', 'Agent ' || a, 'en', 'UTC',
              'active', true,
              {user_base} + CASE a WHEN 1 THEN {member_person} WHEN 2 THEN {broad_person}
                                   WHEN 3 THEN {admin_person} ELSE ((a * 37) % {people}) + 1 END,
              to_timestamp({anchor}) - interval '2 years', to_timestamp({anchor}) - interval '2 years'
       FROM generate_series(1, {service_accounts}) a""",
    "INSERT INTO api_keys (id, user_id, name, key_prefix, key_hash, is_active)"
    " SELECT a, {agent_base} + a, 'bench key', 'spvb' || lpad(a::text, 4, '0'),"
    " encode(sha256(('bench-key-' || a)::bytea), 'hex'), true FROM generate_series(1, {service_accounts}) a",
    # Custom roles, copying the permissions of the seeded ones, with every issue visibility.
    """INSERT INTO roles (id, name, position, assignable, builtin, permissions, issues_visibility,
                          users_visibility, time_entries_visibility, ai_usage_visibility, settings)
       SELECT {role_base} + k, 'Custom role ' || k, 10 + k, true, 0,
              (SELECT permissions FROM roles WHERE name = CASE k % 3 WHEN 0 THEN 'Developer'
                                                              WHEN 1 THEN 'Reporter' ELSE 'Agent' END),
              (ARRAY['default', 'all', 'own'])[k % 3 + 1], 'all', 'own',
              CASE WHEN k % 4 = 0 THEN 'all' ELSE 'own' END, '{}'
       FROM generate_series(1, {custom_roles}) k""",
    "INSERT INTO user_groups (id, name, description) SELECT k, 'Group ' || k, 'A synthetic group'"
    " FROM generate_series(1, {groups}) k",
    "INSERT INTO user_group_members (group_id, user_id)"
    " SELECT DISTINCT k, {user_base} + bench_gen.pick(k * 1000 + m, 2, {people})"
    " FROM generate_series(1, {groups}) k, generate_series(1, 40) m",
]

PROJECTS = [
    # Project 1 is the largest (the skew puts about 12% of everything there) and is public; 60% are public.
    """INSERT INTO projects (id, name, identifier, key, description, path, is_public, status, issue_sequence,
                             settings, fts_language, created_at, updated_at)
       SELECT g, 'Project ' || g, 'p' || g, 'P' || g, bench_gen.words(g, 3, 12), ('p' || g)::ltree,
              g = 1 OR bench_gen.r(g, 4) < 0.6, 1, 0, '{}',
              CASE WHEN g % 100 = 50 THEN 'simple' END,
              to_timestamp({anchor}) - interval '3 years', to_timestamp({anchor}) - interval '3 years'
       FROM generate_series(1, {projects}) g""",
    "INSERT INTO enabled_modules (project_id, name) SELECT g, m"
    " FROM generate_series(1, {projects}) g,"
    " unnest(ARRAY['issue_tracking', 'wiki', 'time_tracking', 'meetings']) m",
    "INSERT INTO wikis (id, project_id) SELECT g, g FROM generate_series(1, {projects}) g",
    "INSERT INTO versions (id, project_id, name, status, sharing, effective_date)"
    " SELECT (g - 1) * 5 + v, g, 'v' || v || '.0', CASE WHEN v < 3 THEN 'closed' ELSE 'open' END, 'none',"
    " (to_timestamp({anchor}) + (v - 3) * interval '60 days')::date"
    " FROM generate_series(1, {projects}) g, generate_series(1, 5) v",
    "INSERT INTO tags (id, project_id, name) SELECT (g - 1) * 10 + t, g, 'tag-' || t"
    " FROM generate_series(1, {projects}) g, generate_series(1, 10) t",
]

MEMBERS = [
    """CREATE TABLE bench_gen.ids AS
       -- People: 2-8 projects each (the member reader exactly 7, the first being the largest project).
       SELECT DISTINCT ON (u, p) u, p FROM (
           SELECT g AS u,
                  CASE WHEN k = 1 AND g = {member_person} THEN 1
                       ELSE bench_gen.pick(g * 16 + k, 5, {projects}) END AS p
           FROM generate_series(1, {people}) g,
                generate_series(1, CASE WHEN g = {member_person} THEN 7
                                        ELSE 2 + bench_gen.pick(g, 6, 7)::int - 1 END) k
           WHERE g NOT BETWEEN {broad_first} AND {broad_last}
           UNION ALL
           -- The broad members: about {broad_projects} projects each.
           SELECT g, CASE WHEN k = 1 THEN 1 ELSE ((g * 7 + k * 4) % {projects}) + 1 END
           FROM generate_series({broad_first}, {broad_last}) g, generate_series(1, {broad_projects}) k
       ) s""",
    "INSERT INTO members (id, user_id, project_id)"
    " SELECT row_number() OVER (ORDER BY u, p), {user_base} + u, p FROM bench_gen.ids",
    # One role per membership (one in ten has a second): Developer, Reporter, Manager or a custom one.
    """INSERT INTO member_roles (member_id, role_id)
       SELECT m.id, CASE WHEN x < 0.40 THEN (SELECT id FROM roles WHERE name = 'Developer')
                         WHEN x < 0.65 THEN (SELECT id FROM roles WHERE name = 'Reporter')
                         WHEN x < 0.70 THEN (SELECT id FROM roles WHERE name = 'Manager')
                         ELSE {role_base} + bench_gen.pick(m.id, 8, {custom_roles}) END
       FROM (SELECT id, bench_gen.r(id, 7) AS x FROM members) m""",
    """INSERT INTO member_roles (member_id, role_id)
       SELECT id, {role_base} + bench_gen.pick(id, 10, {custom_roles}) FROM members
       WHERE bench_gen.r(id, 9) < 0.1
         AND {role_base} + bench_gen.pick(id, 10, {custom_roles}) NOT IN
             (SELECT role_id FROM member_roles mr WHERE mr.member_id = members.id)""",
    # Agents are members (role Agent) of the projects of the person they work for.
    """INSERT INTO members (id, user_id, project_id)
       SELECT (SELECT max(id) FROM members) + row_number() OVER (ORDER BY a.id, m.project_id), a.id, m.project_id
       FROM users a JOIN members m ON m.user_id = a.works_for_id
       WHERE a.is_service_account AND a.works_for_id IS NOT NULL""",
    """INSERT INTO member_roles (member_id, role_id)
       SELECT m.id, (SELECT id FROM roles WHERE name = 'Agent')
       FROM members m JOIN users u ON u.id = m.user_id WHERE u.is_service_account""",
    "DROP TABLE bench_gen.ids",
]

# ---------------------------------------------------------------------------
# Issues and their trees
# ---------------------------------------------------------------------------

ISSUES = [
    """INSERT INTO issues (id, project_id, project_key, sequence_number, tracker_id, status_id, priority_id,
                           author_id, assigned_to_id, subject, description, issue_metadata, fixed_version_id,
                           start_date, due_date, closed_on, is_private, created_at, updated_at, lock_version,
                           root_id, lft, rgt, done_ratio)
       SELECT g, p, 'P' || p, row_number() OVER (PARTITION BY p ORDER BY g),
              bench_gen.pick(g, 21, 4),
              s.status, CASE WHEN bench_gen.r(g, 22) < 0.6 THEN 2 ELSE bench_gen.pick(g, 23, 5) END,
              {user_base} + bench_gen.pick(g, 24, {people}),
              CASE WHEN p = 1 AND bench_gen.r(g, 25) < 0.5 THEN {user_base} + {assignee_hub}
                   WHEN bench_gen.r(g, 25) < 0.6 THEN {user_base} + bench_gen.pick(g, 26, {people}) END,
              initcap(bench_gen.words(g, 27, 4 + bench_gen.pick(g, 28, 5)::int)),
              bench_gen.words(g, 29, 15 + bench_gen.pick(g, 30, 45)::int),
              CASE WHEN bench_gen.r(g, 31) < 0.3 THEN jsonb_build_object(
                  'component', 'c' || bench_gen.pick(g, 32, 12),
                  'labels', jsonb_build_array('l' || bench_gen.pick(g, 33, 20), 'l' || bench_gen.pick(g, 34, 20)),
                  'points', bench_gen.pick(g, 35, 8)) ELSE '{}' END,
              CASE WHEN p = 1 AND bench_gen.r(g, 36) < 0.5 THEN 1
                   WHEN bench_gen.r(g, 36) < 0.4 THEN (p - 1) * 5 + bench_gen.pick(g, 37, 5) END,
              CASE WHEN bench_gen.r(g, 38) < 0.25
                   THEN (c - bench_gen.pick(g, 39, 30)::int * interval '1 day')::date END,
              CASE WHEN bench_gen.r(g, 38) < 0.25
                   THEN (c + bench_gen.pick(g, 40, 90)::int * interval '1 day')::date END,
              CASE WHEN s.status IN (5, 6) THEN c + (to_timestamp({anchor}) - c) * bench_gen.r(g, 41) END,
              bench_gen.r(g, 42) < 0.05, c, c + (to_timestamp({anchor}) - c) * bench_gen.r(g, 41), 1, g, 1, 2, 0
       FROM (SELECT g, bench_gen.skew(g, 20, {projects}) AS p, bench_gen.ago(g, 43, 730) AS c,
                    bench_gen.r(g, 44) AS x
             FROM generate_series(1, {issues}) g) i
       CROSS JOIN LATERAL (SELECT CASE WHEN i.x < 0.55 THEN 1 WHEN i.x < 0.70 THEN 2 WHEN i.x < 0.75 THEN 4
                                       WHEN i.x < 0.85 THEN 3 WHEN i.x < 0.95 THEN 5 ELSE 6 END AS status) s""",
    "UPDATE projects p SET issue_sequence = s.n FROM"
    " (SELECT project_id, max(sequence_number) AS n FROM issues GROUP BY project_id) s WHERE s.project_id = p.id",
    # Project 1: an epic (#1) with {epic_children} children, then a {tree_nodes}-node tree (4 children per node).
    """UPDATE issues c SET parent_id = p.id FROM issues p
       WHERE c.project_id = 1 AND p.project_id = 1 AND p.sequence_number = 1
         AND c.sequence_number BETWEEN 2 AND {epic_children} + 1""",
    """UPDATE issues c SET parent_id = p.id FROM issues p
       WHERE c.project_id = 1 AND p.project_id = 1
         AND c.sequence_number BETWEEN {tree_root} + 1 AND {tree_root} + {tree_nodes} - 1
         AND p.sequence_number = {tree_root} + (c.sequence_number - {tree_root} - 1) / 4""",
    # Everywhere else: small trees, issue 10k with up to three children 10k+1 .. 10k+3.
    """UPDATE issues c SET parent_id = p.id FROM issues p
       WHERE p.project_id = c.project_id AND c.sequence_number % 10 BETWEEN 1 AND 3
         AND c.sequence_number > CASE WHEN c.project_id = 1 THEN {tree_root} + {tree_nodes} + 10 ELSE 10 END
         AND p.sequence_number = c.sequence_number - c.sequence_number % 10""",
    "INSERT INTO tag_links (tag_id, issue_id, created_by_id)"
    " SELECT CASE WHEN project_id = 1 AND bench_gen.r(id, 46) < 0.5 THEN 1"
    " ELSE (project_id - 1) * 10 + bench_gen.pick(id, 47, 10) END, id, author_id"
    " FROM issues WHERE (project_id = 1 AND bench_gen.r(id, 46) < 0.5) OR bench_gen.r(id, 45) < 0.3",
]

# ---------------------------------------------------------------------------
# Journals
# ---------------------------------------------------------------------------

JOURNALS = [
    """INSERT INTO journals (id, issue_id, project_id, user_id, notes, is_private, sequence, created_at, updated_at)
       SELECT j.g, i.id, i.project_id, {user_base} + bench_gen.pick(j.g, 51, {people}),
              CASE WHEN j.comment THEN bench_gen.words(j.g, 52, 8 + bench_gen.pick(j.g, 53, 30)::int) END,
              j.comment AND bench_gen.r(j.g, 54) < 0.02,
              row_number() OVER (PARTITION BY i.id ORDER BY j.g),
              i.created_at + (to_timestamp({anchor}) - i.created_at) * bench_gen.r(j.g, 55),
              i.created_at + (to_timestamp({anchor}) - i.created_at) * bench_gen.r(j.g, 55)
       FROM (SELECT g, bench_gen.pick(g, 50, {issues}) AS issue_id, bench_gen.r(g, 56) < {comment_share} AS comment
             FROM generate_series(1, {journals}) g) j
       JOIN issues i ON i.id = j.issue_id""",
    """INSERT INTO journal_details (journal_id, property, prop_key, old_value, new_value)
       SELECT id, 'attr', 'status_id', '1', '2' FROM journals WHERE notes IS NULL
       ORDER BY id LIMIT {journal_details}""",
]

# ---------------------------------------------------------------------------
# Wiki pages and their versions
# ---------------------------------------------------------------------------

WIKI = [
    """INSERT INTO wiki_pages (id, wiki_id, title, slug, created_at, updated_at)
       SELECT g, bench_gen.skew(g, 60, {projects}), 'Page ' || g || ' ' || bench_gen.words(g, 61, 3),
              'page-' || g, bench_gen.ago(g, 62, 900), bench_gen.ago(g, 62, 900)
       FROM generate_series(1, {wiki_pages}) g""",
    # 70% of the pages hang under an earlier page of the same wiki: trees of every depth.
    """UPDATE wiki_pages w SET parent_id = p.id
       FROM (SELECT id, wiki_id, row_number() OVER (PARTITION BY wiki_id ORDER BY id) AS rk FROM wiki_pages) c
       JOIN (SELECT id, wiki_id, row_number() OVER (PARTITION BY wiki_id ORDER BY id) AS rk FROM wiki_pages) p
         ON p.wiki_id = c.wiki_id AND p.rk = 1 + floor((c.rk - 1) * bench_gen.r(c.id, 63))::bigint
       WHERE w.id = c.id AND c.rk > 1 AND bench_gen.r(c.id, 64) < 0.7""",
    # Versions in ascending order, so the trigger keeps the newest one current.
    """INSERT INTO wiki_contents (page_id, author_id, text, version, comments, created_at, updated_at)
       SELECT page_id, {user_base} + bench_gen.pick(g, 65, {people}),
              '# Overview' || E'\\n\\n' || bench_gen.words(g, 66, 40 + bench_gen.pick(g, 67, 60)::int)
              || E'\\n\\n## Details\\n\\n' || bench_gen.words(g, 68, 40 + bench_gen.pick(g, 69, 80)::int)
              || E'\\n\\n## Notes\\n\\n' || bench_gen.words(g, 70, 20 + bench_gen.pick(g, 71, 40)::int),
              version, 'Edit ' || version, p.created_at + version * interval '1 day',
              p.created_at + version * interval '1 day'
       FROM (SELECT g, ((g - 1) % {wiki_pages}) + 1 AS page_id, ((g - 1) / {wiki_pages}) + 1 AS version
             FROM generate_series(1, {wiki_versions}) g) v
       JOIN wiki_pages p ON p.id = v.page_id
       ORDER BY version, page_id""",
    "UPDATE wiki_pages p SET updated_at = c.created_at FROM wiki_contents c WHERE c.page_id = p.id AND c.is_current",
]

# ---------------------------------------------------------------------------
# Search sources and chunks
# ---------------------------------------------------------------------------

SEARCH = [
    "INSERT INTO search_sources (id, source_type, entity_id, project_id)"
    " SELECT id, 'issue', id, project_id FROM issues",
    "INSERT INTO search_sources (id, source_type, entity_id, project_id)"
    " SELECT {issues} + row_number() OVER (ORDER BY id), 'journal', id, project_id"
    " FROM journals WHERE notes IS NOT NULL",
    "INSERT INTO search_sources (id, source_type, entity_id, project_id)"
    " SELECT (SELECT max(id) FROM search_sources) + p.id, 'wiki_page', p.id, w.project_id"
    " FROM wiki_pages p JOIN wikis w ON w.id = p.wiki_id",
    # An issue: subject and description; every other one gets a second chunk.
    """INSERT INTO search_chunks (source_id, chunk_index, content, metadata_json, project_id, source_type, content_hash)
       SELECT s.id, k, t.content,
              jsonb_build_object('source_type', 'issue', 'entity_id', i.id, 'project_id', i.project_id),
              i.project_id, 'issue', sha256(convert_to(t.content, 'UTF8'))
       FROM search_sources s JOIN issues i ON i.id = s.entity_id
       CROSS JOIN LATERAL (VALUES (0, i.subject || E'\\n\\n' || coalesce(i.description, '')),
                                  (1, CASE WHEN i.id % 2 = 0 THEN bench_gen.words(i.id, 75, 60) END)) t(k, content)
       WHERE s.source_type = 'issue' AND t.content IS NOT NULL""",
    """INSERT INTO search_chunks (source_id, chunk_index, content, metadata_json, project_id, source_type, content_hash)
       SELECT s.id, 0, j.notes,
              jsonb_build_object('source_type', 'journal', 'entity_id', j.id, 'project_id', j.project_id),
              j.project_id, 'journal', sha256(convert_to(j.notes, 'UTF8'))
       FROM search_sources s JOIN journals j ON j.id = s.entity_id WHERE s.source_type = 'journal'""",
    # A wiki page: one chunk per section of its current text.
    """INSERT INTO search_chunks (source_id, chunk_index, content, metadata_json, project_id, source_type, content_hash)
       SELECT s.id, t.k - 1, t.part,
              jsonb_build_object('source_type', 'wiki_page', 'entity_id', s.entity_id, 'project_id', s.project_id),
              s.project_id, 'wiki_page', sha256(convert_to(t.part, 'UTF8'))
       FROM search_sources s JOIN wiki_contents c ON c.page_id = s.entity_id AND c.is_current
       CROSS JOIN LATERAL regexp_split_to_table(c.text, E'\\n\\n(?=## )') WITH ORDINALITY t(part, k)
       WHERE s.source_type = 'wiki_page'""",
]

# ---------------------------------------------------------------------------
# Vectors: 384-d, clustered per project (centroid plus noise)
# ---------------------------------------------------------------------------

VECTOR_TABLES = [
    """CREATE TABLE bench_gen.centroid AS
       SELECT p, (SELECT array_agg((bench_gen.r(p * 1000 + d, 80) - 0.5)::real ORDER BY d)
                  FROM generate_series(1, {dimensions}) d)::vector AS v
       FROM generate_series(1, {projects}) p""",
    """CREATE TABLE bench_gen.noise AS
       SELECT k, (SELECT array_agg(((bench_gen.r(k * 1000 + d, 81) - 0.5) * 0.5)::real ORDER BY d)
                  FROM generate_series(1, {dimensions}) d)::vector AS v
       FROM generate_series(0, 1023) k""",
    "CREATE UNIQUE INDEX ON bench_gen.centroid (p)",
    "CREATE UNIQUE INDEX ON bench_gen.noise (k)",
]

VECTORS = [
    """INSERT INTO chunk_embeddings (chunk_id, model_id, embedding, project_id)
       SELECT c.id, {model_id}, (ce.v + n1.v + n2.v)::halfvec, c.project_id
       FROM search_chunks c
       JOIN bench_gen.centroid ce ON ce.p = c.project_id
       JOIN bench_gen.noise n1 ON n1.k = bench_gen.pick(c.id, 82, 1024) - 1
       JOIN bench_gen.noise n2 ON n2.k = bench_gen.pick(c.id, 83, 1024) - 1""",
    """INSERT INTO entity_vectors (search_source_id, model_id, project_id, source_type, vector)
       SELECT s.id, {model_id}, s.project_id, s.source_type, (ce.v + n1.v)::halfvec
       FROM search_sources s
       JOIN bench_gen.centroid ce ON ce.p = s.project_id
       JOIN bench_gen.noise n1 ON n1.k = bench_gen.pick(s.id, 84, 1024) - 1
       WHERE s.source_type IN ('issue', 'wiki_page')""",
    "DROP TABLE bench_gen.centroid",
    "DROP TABLE bench_gen.noise",
]

# ---------------------------------------------------------------------------
# Links and suggested links
# ---------------------------------------------------------------------------

LINKS = [
    # Mentions from issues (60%) and comments (40%); targets skewed hard to the first issues (hubs).
    """CREATE TABLE bench_gen.ids AS
       SELECT row_number() OVER (ORDER BY id) AS rk, id, issue_id, project_id FROM journals WHERE notes IS NOT NULL""",
    "CREATE UNIQUE INDEX ON bench_gen.ids (rk)",
    """INSERT INTO entity_links (source_type, source_issue_id, source_journal_id, source_project_id, kind,
                                 target_type, target_issue_id, target_project_id, prefix_project_id, target_ref,
                                 origin, created_at)
       SELECT CASE WHEN l.from_issue THEN 'issue' ELSE 'journal' END,
              CASE WHEN l.from_issue THEN si.id END, CASE WHEN NOT l.from_issue THEN sj.id END,
              CASE WHEN l.from_issue THEN si.project_id ELSE sj.project_id END,
              'mention', 'issue', t.id, t.project_id, t.project_id, t.project_key || '-' || t.sequence_number,
              'text', bench_gen.ago(l.g, 93, 700)
       FROM (SELECT g, bench_gen.r(g, 90) < 0.6 AS from_issue,
                    LEAST({issues}, floor(power(bench_gen.r(g, 91), 4) * {issues})::bigint + 1) AS target,
                    bench_gen.pick(g, 92, {issues}) AS source_issue,
                    bench_gen.pick(g, 94, (SELECT count(*) FROM bench_gen.ids)) AS source_rank
             FROM generate_series(1, {entity_links}) g) l
       JOIN issues t ON t.id = l.target
       LEFT JOIN issues si ON l.from_issue AND si.id = l.source_issue
       LEFT JOIN bench_gen.ids sj ON NOT l.from_issue AND sj.rk = l.source_rank
       ON CONFLICT DO NOTHING""",
    "DROP TABLE bench_gen.ids",
    # Suggested links: a fifth of the issues get three suggestions to issues of their own project.
    """INSERT INTO entity_suggestions (project_id, target_project_id, model_id, method, source_issue_id,
                                     target_issue_id, score, status, created_at)
       SELECT s.project_id, t.project_id, {model_id}, 'embedding', s.id, t.id,
              0.75 + bench_gen.r(s.id * 4 + k, 96) * 0.2, 'suggested', to_timestamp({anchor}) - interval '1 day'
       FROM issues s CROSS JOIN generate_series(1, 3) k
       JOIN issues t ON t.project_id = s.project_id
                    AND t.sequence_number = 1 + (s.sequence_number + k * 7) % (SELECT issue_sequence FROM projects
                                                                              WHERE id = s.project_id)
       WHERE bench_gen.r(s.id, 95) < 0.2 AND t.id <> s.id
       ON CONFLICT DO NOTHING""",
]

# ---------------------------------------------------------------------------
# Agent connection windows, audit log, AI usage
# ---------------------------------------------------------------------------

AGENT_SESSIONS = [
    # {sessions_per_agent} MCP connection windows per agent, each one hour long, marked on one issue of its projects.
    """INSERT INTO agent_sessions (id, api_key_id, user_id, issue_id, client_name, client_version, client_type,
                                   client_kind, external_session_id, started_at, last_activity_at, ended_at,
                                   tool_call_count, created_at, updated_at)
       SELECT (a - 1) * {sessions_per_agent} + k, a, {agent_base} + a, i.id, 'claude-code', '2.0.0', 'mcp', 'agent',
              'bench-' || a || '-' || k, w.start, w.start + interval '1 hour', w.start + interval '1 hour',
              0, w.start, w.start
       FROM generate_series(1, {service_accounts}) a CROSS JOIN generate_series(1, {sessions_per_agent}) k
       CROSS JOIN LATERAL (SELECT bench_gen.ago(a * 1000 + k, 100, 360) AS start) w
       CROSS JOIN LATERAL (
           SELECT i.id FROM members m JOIN projects p ON p.id = m.project_id
           JOIN issues i ON i.project_id = p.id
                        AND i.sequence_number = bench_gen.pick(a * 1000 + k, 101, LEAST(50, p.issue_sequence))
           WHERE m.user_id = {agent_base} + a AND p.issue_sequence > 0
           ORDER BY bench_gen.r(a * 1000 + k + m.project_id, 107) LIMIT 1) i""",
]

AUDIT = [
    # Agent tool calls ({agent_audit_share} of the rows), inside their window, naming an issue by key.
    """INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, project_id, ip_address,
                                        request_id, user_agent, details, created_at, agent_session_id)
       SELECT CASE WHEN x.k < 0.6 THEN 'issue_read' WHEN x.k < 0.8 THEN 'issue_updated' ELSE 'comment_added' END,
              s.user_id, 'issue', i.id, i.project_id, '198.51.100.' || (s.id % 250 + 1), 'bench-' || g, 'claude-code',
              jsonb_build_object('tool', CASE WHEN x.k < 0.6 THEN 'show_issue' WHEN x.k < 0.8 THEN 'update_issue'
                                              ELSE 'add_comment' END,
                                 'source', 'mcp', 'project_key', i.project_key,
                                 'issue', i.project_key || '-' || i.sequence_number),
              s.started_at + interval '1 hour' * bench_gen.r(g, 104), s.id
       FROM (SELECT g, bench_gen.pick(g, 102, {agent_windows}) AS w, bench_gen.r(g, 103) AS k
             FROM generate_series(1, {agent_audit_rows}) g) x
       JOIN agent_sessions s ON s.id = x.w
       JOIN issues si ON si.id = s.issue_id
       JOIN projects sp ON sp.id = si.project_id
       JOIN issues i ON i.project_id = si.project_id
                    AND i.sequence_number = CASE WHEN bench_gen.r(g, 105) < 0.7 THEN si.sequence_number
                                                 ELSE bench_gen.pick(g, 106, LEAST(40, sp.issue_sequence)) END
       -- In time order: each month's indexes grow at their end, not at random pages.
       ORDER BY 10""",
    # Everything else: sign-ins, searches, reads and permission checks of people over twelve months.
    """INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, project_id, ip_address,
                                        request_id, user_agent, details, created_at)
       SELECT e.event_type, {user_base} + u, CASE WHEN e.issue THEN 'issue' END, CASE WHEN e.issue THEN iss END,
              CASE WHEN e.issue OR e.event_type = 'access_denied' THEN p END,
              (ARRAY['192.0.2.', '198.51.100.', '203.0.113.'])[bench_gen.pick(g, 111, 3)]
                  || bench_gen.pick(u, 112, 250),
              'bench-h-' || g, 'Mozilla/5.0 (bench)',
              CASE e.event_type
                  WHEN 'login_success' THEN jsonb_build_object('login_hint', 'user' || u, 'method', 'password')
                  WHEN 'login_failure' THEN jsonb_build_object('login_hint', 'user' || u, 'reason', 'bad_password')
                  WHEN 'search_query' THEN jsonb_build_object('query', bench_gen.words(g, 113, 2), 'mode', 'keyword')
                  WHEN 'member_change' THEN jsonb_build_object('target_login', 'user' || ((u * 13) % {people} + 1),
                                                               'target_user_id', {user_base} + (u * 13) % {people} + 1,
                                                               'action', 'added')
                  ELSE jsonb_build_object('issue', 'P' || p || '-' || bench_gen.pick(g, 114, 30), 'source', 'web')
              END,
              bench_gen.ago(g, 115, 360)
       FROM (SELECT g, bench_gen.pick(g, 110, {people}) AS u, bench_gen.skew(g, 116, {projects}) AS p,
                    bench_gen.pick(g, 117, {issues}) AS iss, bench_gen.r(g, 118) AS x
             FROM generate_series(1, {people_audit_rows}) g) r
       CROSS JOIN LATERAL (SELECT CASE WHEN r.x < 0.15 THEN 'login_success' WHEN r.x < 0.18 THEN 'login_failure'
                                       WHEN r.x < 0.30 THEN 'search_query' WHEN r.x < 0.31 THEN 'member_change'
                                       WHEN r.x < 0.36 THEN 'access_denied' WHEN r.x < 0.80 THEN 'issue_read'
                                       ELSE 'resource_access' END AS event_type,
                                  r.x >= 0.36 AND r.x < 0.80 AS issue) e
       ORDER BY 10""",
    # A person whose login changed: the audit rows still name the old one (the former-login filter).
    """INSERT INTO security_audit_logs (event_type, user_id, ip_address, details, created_at)
       SELECT 'member_change', {user_base} + {admin_person}, '192.0.2.10',
              jsonb_build_object('target_login', 'user' || {renamed_person},
                                 'target_user_id', {user_base} + {renamed_person}, 'action', 'added'),
              bench_gen.ago(k, 119, 300)
       FROM generate_series(1, 20) k""",
    "UPDATE users SET login = 'renamed-' || id WHERE id = {user_base} + {renamed_person}",
]

AI_USAGE = [
    # People log usage through the API; agents' usage is reported under their windows' session ids.
    """INSERT INTO ai_usage_entries (project_id, user_id, reporter_user_id, reporter_api_key_id, source,
                                     attribution_method, tool_slug, provider, model, usage_date, started_at,
                                     ended_at, request_count, input, output, cache_read, reasoning, cost_type,
                                     priced_at, marginal_amount, marginal_currency, api_equivalent_amount,
                                     api_equivalent_currency, cost_basis, external_session_id, idempotency_key,
                                     payer, billing_method, created_at, updated_at)
       SELECT e.project_id, e.user_id, e.reporter_id, e.key_id, e.source, e.attribution, e.tool, 'anthropic',
              (ARRAY['claude-haiku-4-5', 'claude-fable-5', 'claude-mythos-5'])[bench_gen.pick(e.who, 121, 3)],
              e.started::date, e.started, e.started + interval '20 minutes', bench_gen.pick(g, 122, 40),
              e.input, e.input / 5, e.input * 2, e.input / 20, e.cost_type, e.started,
              CASE WHEN e.cost_type = 'api' THEN round(e.input * 0.000004, 6) WHEN e.cost_type = 'local' THEN 0 END,
              CASE WHEN e.cost_type IN ('api', 'local') THEN 'USD' END,
              round(e.input * 0.000004, 6), 'USD', 'calculated', e.session, 'bench-' || g,
              'employer', 'none', e.started, e.started
       FROM (SELECT g,
                    CASE WHEN s.agent IS NOT NULL THEN s.agent ELSE u.person END AS who,
                    CASE WHEN s.agent IS NOT NULL THEN s.issue_project
                         ELSE bench_gen.skew(u.person, 123, {projects}) END AS project_id,
                    CASE WHEN s.agent IS NOT NULL THEN s.person ELSE {user_base} + u.person END AS user_id,
                    CASE WHEN s.agent IS NOT NULL THEN s.agent ELSE {user_base} + u.person END AS reporter_id,
                    CASE WHEN s.agent IS NOT NULL THEN s.key_id END AS key_id,
                    CASE WHEN s.agent IS NOT NULL THEN 'mcp' ELSE 'api' END AS source,
                    CASE WHEN s.agent IS NOT NULL THEN 'mcp_session' ELSE 'explicit' END AS attribution,
                    CASE WHEN s.agent IS NOT NULL THEN 'claude-code'
                         ELSE (ARRAY['claude-code', 'codex', 'gemini-cli', 'cursor', 'copilot', 'opencode', 'other'])
                              [bench_gen.pick(u.person, 125, 7)] END AS tool,
                    CASE WHEN s.agent IS NOT NULL THEN s.started_at + interval '5 minutes'
                         ELSE bench_gen.ago(g, 126, 360) END AS started,
                    CASE WHEN s.agent IS NOT NULL THEN s.external_session_id END AS session,
                    1000 + bench_gen.pick(g, 127, 200000) AS input,
                    CASE WHEN bench_gen.r(u.person, 128) < 0.6 THEN 'api'
                         WHEN bench_gen.r(u.person, 128) < 0.9 THEN 'subscription' ELSE 'local' END AS cost_type
             FROM generate_series(1, {ai_usage_entries}) g
             CROSS JOIN LATERAL (SELECT bench_gen.r(g, 120) < {agent_usage_share} AS is_agent) a
             -- People's usage comes from {ai_people} heavy users, each with one tool, model, project and plan:
             -- many entries a day share a rollup key, as with real reporters.
             CROSS JOIN LATERAL (SELECT bench_gen.pick(g, 124, {ai_people}) AS person) u
             LEFT JOIN LATERAL (
                 SELECT w.user_id AS agent, w.api_key_id AS key_id, wu.works_for_id AS person, w.started_at,
                        w.external_session_id, i.project_id AS issue_project
                 FROM agent_sessions w JOIN users wu ON wu.id = w.user_id JOIN issues i ON i.id = w.issue_id
                 WHERE a.is_agent AND w.id = bench_gen.pick(g, 129, {agent_windows})) s ON true) e""",
]

#: Tables whose ``id`` sequence follows the explicit ids the generator wrote.
SEQUENCED = (
    "users", "api_keys", "roles", "user_groups", "user_group_members", "projects", "enabled_modules", "wikis",
    "versions", "tags", "tag_links", "members", "member_roles", "issues", "journals", "journal_details",
    "wiki_pages", "wiki_contents", "search_sources", "search_chunks", "entity_links", "entity_suggestions",
    "agent_sessions", "security_audit_logs", "ai_usage_entries",
)  # fmt: skip
