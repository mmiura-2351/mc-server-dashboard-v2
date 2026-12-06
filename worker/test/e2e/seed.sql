-- The server the cross-language round trip (datatransfer_e2e_test.go) publishes
-- and hydrates. The API serves a hydrate only to the Worker the server is
-- assigned to (issue #4005), so the row is assigned to the test's Worker. Apply it
-- after `alembic upgrade head`; it is safe to apply again.
INSERT INTO community (id, name, created_at, updated_at)
VALUES ('11111111-1111-1111-1111-111111111111', 'e2e', now(), now())
ON CONFLICT (id) DO NOTHING;

INSERT INTO server (
    id, community_id, name, slug, mc_edition, mc_version, server_type, config,
    desired_state, observed_state, assigned_worker_id, created_at, updated_at
)
VALUES (
    '33333333-3333-3333-3333-333333333333',
    '11111111-1111-1111-1111-111111111111',
    'e2e', 'e2e', 'java', '1.21.1', 'vanilla', '{}',
    'running', 'running', '22222222-2222-2222-2222-222222222222', now(), now()
)
ON CONFLICT (id) DO NOTHING;
