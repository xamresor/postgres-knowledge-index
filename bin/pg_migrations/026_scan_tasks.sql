-- The MCP tasks of a pass of `docs_scan` (add-on `docs-cards`; bin/mcp_tasks.py, addons/docs-cards/cards_scan.py):
-- SHA-256 of the task id -> {who, at, projects, args, notes, fps}. Several calls may hold a handle of one pass.
ALTER TABLE doc_scan_jobs ADD COLUMN tasks jsonb NOT NULL DEFAULT '{}';
