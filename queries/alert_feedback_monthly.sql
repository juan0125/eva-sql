-- 최근 1개월 ALERT 분석 건수와 피드백(CORRECT / INCORRECT / NONE) 분포
--
-- 사용: uv run eva-sql run queries/alert_feedback_monthly.sql -g prod
--
-- 기준
--   - ALERT      : analysis.label = 'ALERT'
--   - 기간       : analysis.timestamp 가 지금부터 1개월 이내. timestamp 는 UTC 로 저장되므로 UTC_TIMESTAMP() 기준
--   - 피드백     : analysis 하나에 feedback 이 여러 개일 수 있어 가장 최근 것 1개만 센다
--                  (앱 CRUDFeedback.get_by_alert_period 와 같은 정렬: timestamp DESC, seq DESC)
--   - NONE       : 피드백 행이 없거나, feedback 값이 NULL 또는 'NONE'
--   - correct + incorrect + none = alert_total
--   - MySQL 8.0 이상 (윈도 함수 사용)

WITH target AS (
    SELECT a.seq
    FROM analysis a
    WHERE a.label = 'ALERT'
      AND a.timestamp >= UTC_TIMESTAMP() - INTERVAL 1 MONTH
),
latest_feedback AS (
    SELECT f.analysis_seq,
           f.feedback,
           ROW_NUMBER() OVER (PARTITION BY f.analysis_seq ORDER BY f.timestamp DESC, f.seq DESC) AS rn
    FROM feedback f
    JOIN target t ON t.seq = f.analysis_seq
)
SELECT COUNT(*)                                                        AS alert_total,
       COALESCE(SUM(lf.feedback = 'CORRECT'), 0)                       AS correct,
       COALESCE(SUM(lf.feedback = 'INCORRECT'), 0)                     AS incorrect,
       COALESCE(SUM(lf.feedback IS NULL OR lf.feedback = 'NONE'), 0)   AS none
FROM target t
LEFT JOIN latest_feedback lf
       ON lf.analysis_seq = t.seq
      AND lf.rn = 1;
