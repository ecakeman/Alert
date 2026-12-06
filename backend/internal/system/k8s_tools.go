package system

import (
	"context"
	"database/sql"

	"github.com/google/uuid"
)

// KubernetesToolTarget 来自已保存的服务配置，不接受模型提供 namespace 或资源名。
type KubernetesToolTarget struct {
	TargetID  uuid.UUID              `json:"target_id"`
	TargetKey string                 `json:"target_key"`
	Config    KubernetesTargetConfig `json:"config"`
}

// DiagnosisKubernetesTargets 只允许当前执行中的诊断代次读取本服务的启用目标。
// 诊断取证不写采样、来源状态或诊断输入版本。
func (s *Store) DiagnosisKubernetesTargets(ctx context.Context, taskID, episodeID uuid.UUID, generation, version int64) ([]KubernetesToolTarget, error) {
	rows, err := s.DB.QueryContext(ctx, `
		SELECT mt.target_id, mt.target_key, mt.config
		FROM alertflow_system.agent_tasks task
		JOIN alertflow_system.episodes ep ON ep.episode_id=task.episode_id
		JOIN alertflow_system.services svc ON svc.service_id=ep.service_id
		LEFT JOIN alertflow_system.service_monitor_targets mt ON mt.service_id=svc.service_id
		  AND mt.target_type='KUBERNETES' AND mt.enabled AND mt.deleted_at IS NULL
		WHERE task.task_id=? AND task.episode_id=? AND task.execution_generation=?
		  AND task.input_version_to=? AND task.task_type='DIAGNOSIS' AND task.status='RUNNING'
		  AND task.lease_until > ?
		  AND ep.status='ACTIVE' AND svc.enabled AND svc.deleted_at IS NULL
		ORDER BY mt.target_key`, taskID, episodeID, generation, version, s.now())
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	targets := []KubernetesToolTarget{}
	visible := false
	for rows.Next() {
		visible = true
		var id, key sql.NullString
		var config []byte
		if err := rows.Scan(&id, &key, &config); err != nil {
			return nil, err
		}
		if !id.Valid {
			continue
		}
		cfg, err := ParseKubernetesTargetConfig(config)
		if err != nil {
			return nil, err
		}
		targets = append(targets, KubernetesToolTarget{TargetID: uuid.MustParse(id.String), TargetKey: key.String, Config: cfg})
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	if !visible {
		return nil, errCode("TASK_NOT_VISIBLE", "Kubernetes tools require the current running diagnosis task", 409)
	}
	return targets, nil
}
