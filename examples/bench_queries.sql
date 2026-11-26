-- Statements a stress script runs against the fixed bench table name.
-- They are safe to run at any time: the name always resolves to a complete
-- copy (old version or new version), never to a partially built one.
USE account_audit;

-- 1) Simple point lookup by primary key.
SELECT id, tenant_id, login_name, region_code, status
  FROM account_bench
 WHERE id = 1001;

-- 2) Login lookup on the migrated column (uses uk_login_name).
SELECT id, login_name
  FROM account_bench
 WHERE login_name = 'alice';

-- 3) A read that scans everything; useful to keep a query running across a
--    refresh and observe that no partial data is ever returned.
SELECT COUNT(*) AS rows_now,
       COUNT(DISTINCT login_name) AS distinct_logins,
       MIN(id) AS min_id,
       MAX(id) AS max_id
  FROM account_bench;

-- 4) Prove the copy matches the live account table right now.
--    (CHECKSUM TABLE is a full scan and is only for manual verification.)
CHECKSUM TABLE account, account_bench;

-- 5) Which version is published?  A refresh copies a single committed
--    snapshot of account, so rows added to account after a refresh do not
--    appear until the next refresh.
SELECT COUNT(*) AS bench_rows FROM account_bench;
SELECT COUNT(*) AS source_rows FROM account;
