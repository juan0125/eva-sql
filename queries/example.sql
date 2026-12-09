-- 예시: 서버마다 테이블 행 수 비교
-- 사용: uv run eva-sql run queries/example.sql -g prod

SELECT DATABASE() AS db, VERSION() AS version;

SELECT table_name, table_rows, ROUND((data_length + index_length) / 1024 / 1024, 1) AS size_mb
FROM information_schema.tables
WHERE table_schema = DATABASE()
ORDER BY data_length + index_length DESC
LIMIT 10;
