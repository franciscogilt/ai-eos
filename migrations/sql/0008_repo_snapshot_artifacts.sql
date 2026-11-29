-- Repository snapshots (the workflow's repository at its pinned base commit) are kept in the
-- artifact store, so a restarted gateway worker does not download them from GitHub again.
ALTER TABLE artifacts DROP CONSTRAINT artifacts_kind_check;
ALTER TABLE artifacts ADD CONSTRAINT artifacts_kind_check CHECK (kind IN (
    'request', 'requirements_spec', 'architecture_design', 'plan',
    'patch', 'test_report', 'security_report', 'review_report',
    'execution_log', 'agent_output', 'tool_result', 'repo_snapshot', 'other'));
