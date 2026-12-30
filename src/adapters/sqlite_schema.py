"""Static parameterized SQLite schema DDL and query literals for Context A.

All SQL statements are module-level constants using `?` bind parameters and
SQLite `json_each(?)` table-valued functions with zero string interpolation.
"""

from __future__ import annotations

# All 7 tables and 2 query indexes required by docs/ARCHITECTURE.md §6.
SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS SOURCES (source_id TEXT PRIMARY KEY,
 seed_url TEXT NOT NULL,source_locale TEXT NOT NULL,primary_tier TEXT NOT NULL,
 allowed_hosts_json TEXT NOT NULL,path_prefixes_json TEXT NOT NULL,etag TEXT,last_modified TEXT,
 license_type TEXT NOT NULL,last_polled_at TEXT);
CREATE TABLE IF NOT EXISTS CONTENT_ITEMS (item_id TEXT PRIMARY KEY,
 source_id TEXT NOT NULL REFERENCES SOURCES(source_id),canonical_url TEXT NOT NULL UNIQUE,
 source_locale TEXT NOT NULL,title TEXT NOT NULL,lifecycle_state TEXT NOT NULL,
 latest_content_sha256 TEXT NOT NULL,simhash_64 TEXT NOT NULL,cluster_parent_id TEXT,
 retry_count INTEGER NOT NULL DEFAULT 0,attribution_text TEXT NOT NULL,discovered_at TEXT NOT NULL,
 updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_content_items_state_updated
 ON CONTENT_ITEMS(lifecycle_state,updated_at);
CREATE TABLE IF NOT EXISTS CONTENT_REVISIONS (revision_id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES CONTENT_ITEMS(item_id),revision_number INTEGER NOT NULL,
 content_sha256 TEXT NOT NULL,delta_ratio REAL NOT NULL,word_count INTEGER NOT NULL,
 markdown_body TEXT NOT NULL,retrieved_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS TRIAGE_EVALUATIONS (eval_id TEXT PRIMARY KEY,
 revision_id TEXT NOT NULL REFERENCES CONTENT_REVISIONS(revision_id),
 audience_profile_id TEXT NOT NULL,weighted_score REAL NOT NULL,depth_score INTEGER NOT NULL,
 visual_score INTEGER NOT NULL,learner_relevance_score INTEGER NOT NULL,
 language_gap_score INTEGER NOT NULL,hook_score INTEGER NOT NULL,recommended_format TEXT,
 learner_angles_json TEXT NOT NULL,rationale_json TEXT NOT NULL,model_name TEXT NOT NULL,
 evaluated_at TEXT NOT NULL,
 recommended_archetype TEXT NOT NULL DEFAULT 'CONCEPT_EXPLAINER');
CREATE TABLE IF NOT EXISTS HITL_DECISIONS (decision_id TEXT PRIMARY KEY,
 eval_id TEXT NOT NULL REFERENCES TRIAGE_EVALUATIONS(eval_id),gate_name TEXT NOT NULL,
 decision TEXT NOT NULL,chosen_format TEXT,target_locales_json TEXT NOT NULL,
 human_notes TEXT,decided_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS SYNTHESIS_BRIEFS (brief_id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES CONTENT_ITEMS(item_id),schema_version TEXT NOT NULL,
 target_locales_json TEXT NOT NULL,brief_json_path TEXT NOT NULL,brief_sha256 TEXT NOT NULL,
 created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS API_BUDGET_LEDGER (entry_id TEXT PRIMARY KEY,
 billing_month TEXT NOT NULL,provider TEXT NOT NULL,operation TEXT NOT NULL,
 input_tokens INTEGER NOT NULL DEFAULT 0,output_tokens INTEGER NOT NULL DEFAULT 0,
 tts_chars INTEGER NOT NULL DEFAULT 0,estimated_usd REAL NOT NULL,recorded_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_budget_ledger_month ON API_BUDGET_LEDGER(billing_month);"""

# Upsert source definitions without overwriting conditional HTTP poll headers.
UPSERT_SOURCE_SQL = """INSERT INTO SOURCES (source_id,seed_url,source_locale,primary_tier,
allowed_hosts_json,path_prefixes_json,license_type) VALUES (?,?,?,?,?,?,?) ON CONFLICT(source_id)
DO UPDATE SET seed_url=excluded.seed_url,source_locale=excluded.source_locale,
primary_tier=excluded.primary_tier,allowed_hosts_json=excluded.allowed_hosts_json,
path_prefixes_json=excluded.path_prefixes_json,license_type=excluded.license_type"""

# Preserve discovered_at on upsert so original discovery timestamps stay immutable.
UPSERT_ITEM_SQL = """INSERT INTO CONTENT_ITEMS (item_id,source_id,canonical_url,source_locale,
title,lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,
attribution_text,discovered_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(item_id) DO UPDATE SET source_id=excluded.source_id,
canonical_url=excluded.canonical_url,source_locale=excluded.source_locale,title=excluded.title,
lifecycle_state=excluded.lifecycle_state,latest_content_sha256=excluded.latest_content_sha256,
simhash_64=excluded.simhash_64,cluster_parent_id=excluded.cluster_parent_id,
retry_count=excluded.retry_count,attribution_text=excluded.attribution_text,
updated_at=excluded.updated_at"""

# Persist immutable content revision snapshots for delta and heading diffing.
UPSERT_REV_SQL = """INSERT INTO CONTENT_REVISIONS (revision_id,item_id,revision_number,
content_sha256,delta_ratio,word_count,markdown_body,retrieved_at) VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(revision_id) DO UPDATE SET item_id=excluded.item_id,
revision_number=excluded.revision_number,content_sha256=excluded.content_sha256,
delta_ratio=excluded.delta_ratio,word_count=excluded.word_count,
markdown_body=excluded.markdown_body,retrieved_at=excluded.retrieved_at"""

# Idempotent column migration applied on pre-PR-#53 databases during repository startup.
ALTER_EVALS_ADD_ARCHETYPE_SQL = (
    "ALTER TABLE TRIAGE_EVALUATIONS ADD COLUMN "
    "recommended_archetype TEXT NOT NULL DEFAULT 'CONCEPT_EXPLAINER';"
)

# Store Stage-1 rubric scores and classified content archetype linked via revision_id.
UPSERT_EVAL_SQL = """INSERT INTO TRIAGE_EVALUATIONS (eval_id,revision_id,audience_profile_id,
weighted_score,depth_score,visual_score,learner_relevance_score,language_gap_score,hook_score,
recommended_format,learner_angles_json,rationale_json,model_name,evaluated_at,
recommended_archetype)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(eval_id) DO UPDATE SET
revision_id=excluded.revision_id,audience_profile_id=excluded.audience_profile_id,
weighted_score=excluded.weighted_score,depth_score=excluded.depth_score,
visual_score=excluded.visual_score,learner_relevance_score=excluded.learner_relevance_score,
language_gap_score=excluded.language_gap_score,hook_score=excluded.hook_score,
recommended_format=excluded.recommended_format,learner_angles_json=excluded.learner_angles_json,
rationale_json=excluded.rationale_json,model_name=excluded.model_name,
evaluated_at=excluded.evaluated_at,recommended_archetype=excluded.recommended_archetype"""

UPSERT_BRIEF_SQL = """INSERT INTO SYNTHESIS_BRIEFS (brief_id,item_id,schema_version,
target_locales_json,brief_json_path,brief_sha256,created_at) VALUES (?,?,?,?,?,?,?)
ON CONFLICT(brief_id) DO UPDATE SET item_id=excluded.item_id,
schema_version=excluded.schema_version,target_locales_json=excluded.target_locales_json,
brief_json_path=excluded.brief_json_path,brief_sha256=excluded.brief_sha256,
created_at=excluded.created_at"""

INSERT_BUDGET_SQL = """INSERT INTO API_BUDGET_LEDGER (entry_id,billing_month,provider,operation,
input_tokens,output_tokens,tts_chars,estimated_usd,recorded_at) VALUES (?,?,?,?,?,?,?,?,?)"""

# Parameterized JSON1 IN query avoids dynamic `?` placeholder string interpolation.
SELECT_ITEMS_BY_URLS_SQL = """SELECT item_id,source_id,canonical_url,source_locale,title,
lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,attribution_text,
discovered_at,updated_at FROM CONTENT_ITEMS
WHERE canonical_url IN (SELECT value FROM json_each(?))"""

SELECT_ITEMS_BY_STATE_SQL = """SELECT item_id,source_id,canonical_url,source_locale,title,
lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,attribution_text,
discovered_at,updated_at FROM CONTENT_ITEMS WHERE lifecycle_state=?
ORDER BY updated_at ASC, rowid ASC LIMIT ?"""

# Windowed batch query returning the newest revision per item_id in one pass.
SELECT_LATEST_REVS_BY_ITEMS_SQL = """SELECT revision_id,item_id,revision_number,content_sha256,
delta_ratio,word_count,markdown_body,retrieved_at FROM (
SELECT revision_id,item_id,revision_number,content_sha256,delta_ratio,word_count,markdown_body,
retrieved_at,ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY revision_number DESC,
retrieved_at DESC, rowid DESC) AS rn FROM CONTENT_REVISIONS
WHERE item_id IN (SELECT value FROM json_each(?))) WHERE rn=1"""

# Windowed batch query joining latest triage evaluation back to its item_id.
SELECT_LATEST_EVALS_BY_ITEMS_SQL = """SELECT item_id,eval_id,revision_id,audience_profile_id,
weighted_score,depth_score,visual_score,learner_relevance_score,language_gap_score,hook_score,
recommended_format,learner_angles_json,rationale_json,model_name,evaluated_at,
recommended_archetype FROM (
SELECT r.item_id,e.eval_id,e.revision_id,e.audience_profile_id,e.weighted_score,
e.depth_score,e.visual_score,e.learner_relevance_score,e.language_gap_score,e.hook_score,
e.recommended_format,e.learner_angles_json,e.rationale_json,e.model_name,e.evaluated_at,
e.recommended_archetype,
ROW_NUMBER() OVER (PARTITION BY r.item_id ORDER BY e.evaluated_at DESC, r.revision_number DESC,
e.rowid DESC) AS rn FROM TRIAGE_EVALUATIONS e JOIN CONTENT_REVISIONS r
ON r.revision_id=e.revision_id WHERE r.item_id IN (SELECT value FROM json_each(?))) WHERE rn=1"""

# Ordered child items attached to a canonical parent item via flat 1-level clustering.
SELECT_CLUSTERED_CHILDREN_SQL = """SELECT item_id,source_id,canonical_url,source_locale,title,
lifecycle_state,latest_content_sha256,simhash_64,cluster_parent_id,retry_count,attribution_text,
discovered_at,updated_at FROM CONTENT_ITEMS WHERE cluster_parent_id=?
ORDER BY discovered_at ASC, rowid ASC"""
