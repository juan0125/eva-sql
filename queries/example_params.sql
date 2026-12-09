-- 파라미터 예시: %(이름)s 자리에 -p 이름=값 이 바인딩됩니다 (pymysql 이 이스케이프).
-- 파라미터를 쓰는 문장 안에서 LIKE 의 % 는 %% 로 써야 합니다.
-- 사용: uv run eva-sql run queries/example_params.sql -s dev -p schema=eva -p prefix=device

SELECT table_name, table_rows
FROM information_schema.tables
WHERE table_schema = %(schema)s
  AND table_name LIKE CONCAT(%(prefix)s, '%%')
ORDER BY table_name;
