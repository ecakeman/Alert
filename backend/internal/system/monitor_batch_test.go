package system

import (
	"context"
	"database/sql"
	"encoding/json"
	"testing"
	"time"

	"github.com/google/uuid"
)

func newMonitorBatchService(t *testing.T, s *Store, failTh, recTh int) ServiceView {
	t.Helper()
	view, err := s.CreateService(context.Background(), CreateServiceInput{
		ServiceKey: "batch-" + uuid.NewString()[:8], Name: "orders", AuthorityProducerID: "order-api",
		Targets: []TargetInput{
			{TargetKey: "a", TargetName: "a", TargetType: "KUBERNETES",
				Config:     json.RawMessage(`{"resource_kind":"Deployment","resource_name":"orders-a"}`),
				IntervalMS: 1000, TimeoutMS: 200, FailureThreshold: failTh, RecoveryThreshold: recTh},
			{TargetKey: "b", TargetName: "b", TargetType: "KUBERNETES",
				Config:     json.RawMessage(`{"resource_kind":"StatefulSet","resource_name":"orders-b"}`),
				IntervalMS: 1000, TimeoutMS: 200, FailureThreshold: failTh, RecoveryThreshold: recTh},
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	return view
}

func TestMonitorBatchValidatesBeforeWriting(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 1, 1)
	ctx := context.Background()
	a := sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", time.Now())
	b := sample(view.ServiceID, view.Targets[1].TargetID, false, "unhealthy", time.Now())
	otherService := b
	otherService.ServiceID = uuid.New()
	for _, tc := range []struct {
		name    string
		samples []MonitorSample
	}{
		{"empty", nil},
		{"mixed services", []MonitorSample{a, otherService}},
		{"duplicate target", []MonitorSample{a, a}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := s.ApplyMonitorSamples(ctx, tc.samples); !IsCode(err, "VALIDATION") {
				t.Fatalf("err = %v", err)
			}
		})
	}
	var points, episodes int
	if err := s.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.service_monitor_points WHERE service_id=?`, view.ServiceID).Scan(&points); err != nil {
		t.Fatal(err)
	}
	if err := s.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.episodes WHERE service_id=?`, view.ServiceID).Scan(&episodes); err != nil {
		t.Fatal(err)
	}
	if points != 0 || episodes != 0 {
		t.Fatalf("invalid batch wrote points=%d episodes=%d", points, episodes)
	}
}

func TestMonitorBatchRollsBackEarlierSamplesOnTargetError(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 1, 1)
	ctx := context.Background()
	for _, tc := range []struct {
		name      string
		targetID  uuid.UUID
		errorCode string
	}{
		{"missing target", uuid.New(), "TARGET_NOT_FOUND"},
		{"disabled target", view.Targets[1].TargetID, "TARGET_DISABLED"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.errorCode == "TARGET_DISABLED" {
				if _, err := s.DB.Exec(`UPDATE alertflow_system.service_monitor_targets SET enabled=FALSE WHERE target_id=?`, tc.targetID); err != nil {
					t.Fatal(err)
				}
			}
			out, err := s.ApplyMonitorSamples(ctx, []MonitorSample{
				sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", time.Now()),
				sample(view.ServiceID, tc.targetID, false, "unhealthy", time.Now()),
			})
			if !IsCode(err, tc.errorCode) || out.PointID != uuid.Nil || out.EpisodeID != uuid.Nil {
				t.Fatalf("out=%+v err=%v", out, err)
			}
			var points, failures int
			var state string
			if err := s.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.service_monitor_points WHERE service_id=?`, view.ServiceID).Scan(&points); err != nil {
				t.Fatal(err)
			}
			if err := s.DB.QueryRow(`SELECT status, consecutive_failures FROM alertflow_system.service_monitor_target_states WHERE target_id=?`, view.Targets[0].TargetID).Scan(&state, &failures); err != nil {
				t.Fatal(err)
			}
			if points != 0 || failures != 0 || state != StatusUnknown {
				t.Fatalf("partial commit: points=%d failures=%d state=%s", points, failures, state)
			}
		})
	}
}

func TestMonitorBatchCreatesOneInputVersionAndKeepsAllEvidenceVisible(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 2, 2)
	ctx := context.Background()
	base := time.Date(2026, 11, 30, 8, 0, 0, 0, time.UTC)
	batch := []MonitorSample{
		sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", base),
		sample(view.ServiceID, view.Targets[1].TargetID, false, "unhealthy", base),
	}
	first, err := s.ApplyMonitorSamples(ctx, batch)
	if err != nil || first.EpisodeID != uuid.Nil || first.MonitorStatus != StatusUnknown {
		t.Fatalf("before threshold: %+v %v", first, err)
	}
	for i := range batch {
		batch[i].ObservedAt = base.Add(time.Second)
	}
	opened, err := s.ApplyMonitorSamples(ctx, batch)
	if err != nil || !opened.CreatedEpisode || opened.InputVersion != 1 || opened.PointID != uuid.Nil || opened.MonitorStatus != StatusAbnormal {
		t.Fatalf("batch result: %+v %v", opened, err)
	}
	var refsRaw []byte
	var startSeq, watermark int64
	if err := s.DB.QueryRow(`SELECT changed_refs, monitor_point_watermark FROM alertflow_system.episode_input_versions WHERE episode_id=? AND input_version=1`, opened.EpisodeID).Scan(&refsRaw, &watermark); err != nil {
		t.Fatal(err)
	}
	var refs changedRefs
	if err := json.Unmarshal(refsRaw, &refs); err != nil || len(refs.MonitorPointIDs) != 2 {
		t.Fatalf("refs=%s err=%v", refsRaw, err)
	}
	if err := s.DB.QueryRow(`SELECT monitor_start_point_seq FROM alertflow_system.episodes WHERE episode_id=?`, opened.EpisodeID).Scan(&startSeq); err != nil {
		t.Fatal(err)
	}
	var visible int
	if err := s.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.service_monitor_points WHERE point_id IN (SELECT j.id FROM JSON_TABLE(?, '$[*]' COLUMNS(id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin PATH '$')) AS j) AND point_seq >= ? AND point_seq <= ?`, string(jsonStringList(refs.MonitorPointIDs)), startSeq, watermark).Scan(&visible); err != nil || visible != 2 {
		t.Fatalf("first batch visibility=%d start=%d watermark=%d err=%v", visible, startSeq, watermark, err)
	}
	ep, err := s.GetEpisode(ctx, opened.EpisodeID)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	// 观测先于 Episode 创建，Agent 按通知精确读取时仍应得到整个触发批次。
	records, err := s.QueryTimeline(ctx, *ep.ActiveTaskID, ep.EpisodeID, 1, 1, ep.StartedAt, ep.StartedAt.Add(time.Minute), refs.MonitorPointIDs, nil)
	if err != nil || len(records) != 2 {
		t.Fatalf("task evidence records=%d err=%v", len(records), err)
	}
	for i := range batch {
		batch[i].ObservedAt = base.Add(2 * time.Second)
	}
	unchanged, err := s.ApplyMonitorSamples(ctx, batch)
	if err != nil || unchanged.InputVersion != 1 || unchanged.CreatedEpisode {
		t.Fatalf("identical batch must not enqueue another diagnosis: %+v %v", unchanged, err)
	}
}

func TestMonitorBatchSwappedFailuresDoNotCreateAnIntermediateRecovery(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 1, 1)
	ctx := context.Background()
	base := time.Date(2026, 11, 30, 9, 0, 0, 0, time.UTC)
	opened, err := s.ApplyMonitorSamples(ctx, []MonitorSample{
		sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", base),
		sample(view.ServiceID, view.Targets[1].TargetID, true, "healthy", base),
	})
	if err != nil {
		t.Fatal(err)
	}
	raw, ev := appBody("batch-app-normal", "HEALTH_STATUS", StatusNormal, nil)
	if _, err := s.ApplyAppEvent(ctx, view.ServiceID, ev, raw); err != nil {
		t.Fatal(err)
	}
	before, err := s.GetEpisode(ctx, opened.EpisodeID)
	if err != nil {
		t.Fatal(err)
	}
	// A 恢复而 B 同轮故障。若逐条聚合，中间会生成一版虚假的全正常输入。
	swapped, err := s.ApplyMonitorSamples(ctx, []MonitorSample{
		sample(view.ServiceID, view.Targets[0].TargetID, true, "healthy", base.Add(time.Second)),
		sample(view.ServiceID, view.Targets[1].TargetID, false, "unhealthy", base.Add(time.Second)),
	})
	if err != nil || swapped.EpisodeID != before.EpisodeID || swapped.InputVersion != before.InputVersion+1 || swapped.MonitorStatus != StatusAbnormal {
		t.Fatalf("swap=%+v before=%+v err=%v", swapped, before, err)
	}
	after, err := s.GetEpisode(ctx, before.EpisodeID)
	if err != nil || after.ResolutionPending || after.FinalInputVersion != nil || after.Status != EpisodeActive {
		t.Fatalf("false recovery: %+v err=%v", after, err)
	}
	var archiveTasks int
	if err := s.DB.QueryRow(`SELECT COUNT(*) FROM alertflow_system.agent_tasks WHERE episode_id=? AND task_type='ARCHIVE'`, before.EpisodeID).Scan(&archiveTasks); err != nil || archiveTasks != 0 {
		t.Fatalf("archive tasks=%d err=%v", archiveTasks, err)
	}

	// 同轮均恢复后只冻结一版最终输入，并等待已有诊断队列完成。
	recovered, err := s.ApplyMonitorSamples(ctx, []MonitorSample{
		sample(view.ServiceID, view.Targets[0].TargetID, true, "healthy", base.Add(2*time.Second)),
		sample(view.ServiceID, view.Targets[1].TargetID, true, "healthy", base.Add(2*time.Second)),
	})
	if err != nil || recovered.MonitorStatus != StatusNormal || recovered.InputVersion != swapped.InputVersion+1 {
		t.Fatalf("recovered=%+v err=%v", recovered, err)
	}
	closing, err := s.GetEpisode(ctx, before.EpisodeID)
	if err != nil || !closing.ResolutionPending || closing.Status != EpisodeActive || closing.FinalInputVersion == nil || *closing.FinalInputVersion != recovered.InputVersion {
		t.Fatalf("closing=%+v err=%v", closing, err)
	}
	for i := 0; i < 5; i++ {
		current, err := s.GetEpisode(ctx, before.EpisodeID)
		if err != nil {
			t.Fatal(err)
		}
		if current.Status == EpisodeResolved {
			if current.ActiveTaskType != TaskArchive {
				t.Fatalf("resolved without archive task: %+v", current)
			}
			return
		}
		if current.ActiveTaskID == nil || current.ActiveTaskType != TaskDiagnosis {
			t.Fatalf("expected remaining diagnosis: %+v", current)
		}
		var to, generation int64
		if err := s.DB.QueryRow(`SELECT input_version_to, execution_generation FROM alertflow_system.agent_tasks WHERE task_id=?`, *current.ActiveTaskID).Scan(&to, &generation); err != nil {
			t.Fatal(err)
		}
		ack, err := s.CompleteTask(ctx, CompleteInput{
			TaskID: *current.ActiveTaskID, EpisodeID: current.EpisodeID, TaskType: TaskDiagnosis,
			Generation: generation, Outcome: "SUCCEEDED", ProcessedInputVersion: to,
		})
		if err != nil || !ack.Accepted {
			t.Fatalf("diagnosis completion: %+v %v", ack, err)
		}
	}
	t.Fatal("final input did not resolve the episode")
}

func TestMonitorBatchRecoveryStillRequiresAnExplicitApplicationNormal(t *testing.T) {
	s := testStore(t)
	view := newMonitorBatchService(t, s, 1, 1)
	ctx := context.Background()
	batch := []MonitorSample{
		sample(view.ServiceID, view.Targets[0].TargetID, false, "unhealthy", time.Now()),
		sample(view.ServiceID, view.Targets[1].TargetID, false, "unhealthy", time.Now()),
	}
	opened, err := s.ApplyMonitorSamples(ctx, batch)
	if err != nil {
		t.Fatal(err)
	}
	for i := range batch {
		batch[i].Success = true
		batch[i].StatusClass = "healthy"
	}
	if _, err := s.ApplyMonitorSamples(ctx, batch); err != nil {
		t.Fatal(err)
	}
	var pending bool
	var final sql.NullInt64
	if err := s.DB.QueryRow(`SELECT resolution_pending, final_input_version FROM alertflow_system.episodes WHERE episode_id=?`, opened.EpisodeID).Scan(&pending, &final); err != nil {
		t.Fatal(err)
	}
	if pending || final.Valid {
		t.Fatalf("UNKNOWN app allowed recovery: pending=%v final=%+v", pending, final)
	}
}
