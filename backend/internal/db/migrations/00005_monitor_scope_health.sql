-- +goose Up
-- Existing installations may have retained a service's NORMAL after changing its required targets.
WITH current_scope AS (
    SELECT svc.service_id, CASE
        WHEN bool_or(st.status='ABNORMAL') THEN 'ABNORMAL'
        WHEN bool_and(st.status='NORMAL') THEN 'NORMAL'
        ELSE 'UNKNOWN'
    END AS status
    FROM system.services svc
    LEFT JOIN system.service_monitor_targets t ON t.service_id=svc.service_id
        AND t.enabled AND t.is_required AND t.deleted_at IS NULL
    LEFT JOIN system.service_monitor_target_states st ON st.target_id=t.target_id
    WHERE svc.deleted_at IS NULL
    GROUP BY svc.service_id
)
UPDATE system.service_source_states src SET status=scope.status, updated_at=now()
FROM current_scope scope
WHERE src.service_id=scope.service_id AND src.source='MONITOR' AND src.status<>scope.status;

UPDATE system.episodes ep SET resolution_pending=FALSE, resolution_pending_at=NULL, final_input_version=NULL, updated_at=now()
FROM system.service_source_states src
WHERE ep.status='ACTIVE' AND ep.resolution_pending AND src.service_id=ep.service_id
  AND src.source='MONITOR' AND src.status<>'NORMAL';

-- +goose Down
-- The former derived state cannot be recovered and must not be synthesized on downgrade.
SELECT 1;
