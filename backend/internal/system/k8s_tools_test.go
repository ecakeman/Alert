package system

import (
	"context"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestKubernetesToolsBoundToCurrentRunningDiagnosis(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 1, 1)
	ctx := context.Background()
	applied, err := s.ApplyMonitorSamples(ctx, []MonitorSample{sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", time.Now()), sample(view.ServiceID, view.Targets[1].TargetID, true, "healthy", time.Now())})
	if err != nil {
		t.Fatal(err)
	}
	ep, err := s.GetEpisode(ctx, applied.EpisodeID)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	task := *ep.ActiveTaskID
	if _, err := s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, 1); !IsCode(err, "TASK_NOT_VISIBLE") {
		t.Fatalf("pending task authorized: %v", err)
	}
	if ack, err := s.ReportTaskStarted(ctx, task, ep.EpisodeID, 1); err != nil || !ack.Accepted {
		t.Fatalf("start=%+v err=%v", ack, err)
	}
	targets, err := s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, 1)
	if err != nil || len(targets) != 2 || targets[0].Config.ResourceName != "orders-a" {
		t.Fatalf("targets=%+v err=%v", targets, err)
	}
	for _, tc := range []struct {
		task, episode uuid.UUID
		gen, version  int64
	}{{uuid.New(), ep.EpisodeID, 1, 1}, {task, uuid.New(), 1, 1}, {task, ep.EpisodeID, 2, 1}, {task, ep.EpisodeID, 1, 2}} {
		if _, err := s.DiagnosisKubernetesTargets(ctx, tc.task, tc.episode, tc.gen, tc.version); !IsCode(err, "TASK_NOT_VISIBLE") {
			t.Fatalf("foreign/stale scope authorized: %+v %v", tc, err)
		}
	}
	if _, err := s.DB.Exec(`UPDATE alertflow_system.service_monitor_targets SET enabled=FALSE WHERE target_id=?`, view.Targets[1].TargetID); err != nil {
		t.Fatal(err)
	}
	targets, err = s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, 1)
	if err != nil || len(targets) != 1 {
		t.Fatalf("disabled target visible: %+v %v", targets, err)
	}
	if _, err := s.DB.Exec(`UPDATE alertflow_system.agent_tasks SET lease_until=UTC_TIMESTAMP(6)-INTERVAL 1 SECOND WHERE task_id=?`, task); err != nil {
		t.Fatal(err)
	}
	if _, err := s.DiagnosisKubernetesTargets(ctx, task, ep.EpisodeID, 1, 1); !IsCode(err, "TASK_NOT_VISIBLE") {
		t.Fatalf("expired task authorized: %v", err)
	}
}
