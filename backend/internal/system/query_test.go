package system

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/google/uuid"
)

// TestEpisodeTimelineMonitorPoints 覆盖时间轴新增的 monitor_points：
// 保留触发点、point_seq 升序、软删目标保留。
func TestEpisodeTimelineMonitorPoints(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	svc, target := newSvc(t, s, 2, 1)
	base := time.Now().UTC()
	apply := func(offset int, class, errClass string) ApplyResult {
		t.Helper()
		res, err := s.ApplyMonitorSample(ctx, MonitorSample{
			ServiceID: svc, TargetID: target, ObservedAt: base.Add(time.Duration(offset) * time.Second),
			Success: false, StatusClass: class, ErrorClass: errClass,
		})
		if err != nil {
			t.Fatal(err)
		}
		return res
	}

	// 第二次失败达到阈值，是这次 Episode 的触发点。
	apply(0, "5xx", "upstream")
	res := apply(1, "5xx", "upstream")
	if !res.CreatedEpisode || res.EpisodeID == uuid.Nil {
		t.Fatalf("episode not created: %+v", res)
	}
	episodeID := res.EpisodeID

	body, err := s.EpisodeTimeline(ctx, episodeID)
	if err != nil {
		t.Fatal(err)
	}
	pts, ok := body["monitor_points"].([]EpisodeMonitorPoint)
	if !ok || len(pts) != 1 || pts[0].PointSeq != body["monitor_start_point_seq"] || pts[0].StatusClass != "5xx" {
		t.Fatalf("missing opening sample: %#v", body["monitor_points"])
	}
	// 旧字段全部保留。
	for _, key := range []string{"episode", "region1_projection", "monitor_start_point_seq", "region2_events", "region3_refs"} {
		if _, ok := body[key]; !ok {
			t.Fatalf("legacy field %q missing", key)
		}
	}

	// Episode 起点之后的点按 point_seq 升序返回。
	apply(2, "timeout", "")
	apply(3, "", "")
	// 目标软删除后，历史采样点仍应保留 target_key/target_type。
	if _, err := s.SoftDeleteTarget(ctx, target); err != nil {
		t.Fatal(err)
	}
	body, err = s.EpisodeTimeline(ctx, episodeID)
	if err != nil {
		t.Fatal(err)
	}
	pts, ok = body["monitor_points"].([]EpisodeMonitorPoint)
	if !ok || len(pts) != 3 {
		t.Fatalf("monitor_points = %#v", body["monitor_points"])
	}
	if !(pts[0].PointSeq < pts[1].PointSeq && pts[1].PointSeq < pts[2].PointSeq) {
		t.Fatalf("point_seq not ascending: %+v", pts)
	}
	if pts[0].TargetID != target || pts[0].TargetKey != "api" || pts[0].TargetType != "HTTP" {
		t.Fatalf("target fields = %+v", pts[0])
	}
	if pts[1].CheckStatus != "FAILURE" || pts[1].StatusClass != "timeout" || pts[1].ErrorClass != "" {
		t.Fatalf("diagnostic fields = %+v", pts[1])
	}
	// 缺省 diagnostic 字段回退为空字符串。
	if pts[2].StatusClass != "" || pts[2].ErrorClass != "" {
		t.Fatalf("default diagnostic fields = %+v", pts[2])
	}
	if pts[0].ObservedAt.IsZero() {
		t.Fatal("observed_at missing")
	}
}

func TestQueryTimelineReadsOpeningEventWithinFrozenVersion(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	svc, target := newSvc(t, s, 1, 1)
	raw, ev := appBody("late-opening", "HEALTH_STATUS", StatusAbnormal, nil)
	result, err := s.ApplyAppEvent(ctx, svc, ev, raw)
	if err != nil {
		t.Fatal(err)
	}
	episode := uuid.MustParse(result.Body["episode_id"].(string))
	ep, err := s.GetEpisode(ctx, episode)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	var eventID string
	if err := s.DB.QueryRow(`SELECT event_record_id FROM alertflow_system.episode_app_events WHERE episode_id=?`, episode).Scan(&eventID); err != nil {
		t.Fatal(err)
	}
	// 后来的监控/应用输入即使在查询时间窗内，也不属于版本一。
	point, err := s.ApplyMonitorSample(ctx, sample(svc, target, false, "5xx", ep.StartedAt.Add(time.Second)))
	if err != nil {
		t.Fatal(err)
	}
	next := ev
	next.EventID, next.EventKind, next.HealthStatus, next.EventTime = "more", "DIAGNOSTIC_INFO", "", ep.StartedAt.Add(time.Second)
	nextRaw, _ := json.Marshal(next)
	if _, err := s.ApplyAppEvent(ctx, svc, next, nextRaw); err != nil {
		t.Fatal(err)
	}
	var laterID string
	if err := s.DB.QueryRow(`SELECT event_record_id FROM alertflow_system.episode_app_events WHERE episode_id=? AND event_id=?`, episode, next.EventID).Scan(&laterID); err != nil {
		t.Fatal(err)
	}
	query := func(pointIDs, eventIDs []string) []TimelineRecord {
		t.Helper()
		records, err := s.QueryTimeline(ctx, *ep.ActiveTaskID, episode, 1, 1, ep.StartedAt, ep.StartedAt.Add(time.Minute), pointIDs, eventIDs)
		if err != nil {
			t.Fatal(err)
		}
		return records
	}
	if records := query([]string{point.PointID.String()}, []string{eventID, laterID}); len(records) != 1 || records[0].RecordID != eventID || !records[0].EventTime.Before(ep.StartedAt) {
		t.Fatalf("exact frozen references: %+v", records)
	}
	if records := query(nil, nil); len(records) != 0 {
		t.Fatalf("unfiltered time window leaked a late or future input: %+v", records)
	}
}

func TestQueryTimelineAppBoundaryInExactAndWindowReads(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	svc, target := newSvc(t, s, 1, 1)
	now := time.Now().UTC()
	previous, err := s.ApplyMonitorSample(ctx, sample(svc, target, true, "2xx", now.Add(-time.Minute)))
	if err != nil {
		t.Fatal(err)
	}
	raw, ev := appBody("app-opening", "HEALTH_STATUS", StatusAbnormal, nil)
	result, err := s.ApplyAppEvent(ctx, svc, ev, raw)
	if err != nil {
		t.Fatal(err)
	}
	episode := uuid.MustParse(result.Body["episode_id"].(string))
	ep, err := s.GetEpisode(ctx, episode)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	// 迟到采样在故障开启后才入库，其观测时间可以比开局前最后一条采样还早。
	current, err := s.ApplyMonitorSample(ctx, sample(svc, target, false, "5xx", now.Add(-2*time.Minute)))
	if err != nil {
		t.Fatal(err)
	}
	ack, err := s.CompleteTask(ctx, CompleteInput{TaskID: *ep.ActiveTaskID, EpisodeID: episode,
		TaskType: TaskDiagnosis, Generation: 1, Outcome: "SUCCEEDED", ProcessedInputVersion: 1})
	if err != nil || !ack.Accepted {
		t.Fatalf("advance to batch two: %+v err=%v", ack, err)
	}
	ep, err = s.GetEpisode(ctx, episode)
	if err != nil || ep.ActiveTaskID == nil {
		t.Fatalf("episode=%+v err=%v", ep, err)
	}
	for _, ids := range [][]string{{previous.PointID.String(), current.PointID.String()}, nil} {
		records, err := s.QueryTimeline(ctx, *ep.ActiveTaskID, episode, 2, 1, now.Add(-time.Hour), now.Add(time.Hour), ids, nil)
		if err != nil || len(records) != 1 || records[0].RecordID != current.PointID.String() {
			t.Fatalf("app bounds for ids=%v: %+v err=%v", ids, records, err)
		}
	}
}

func TestEpisodeTimelineStopsAtRecovery(t *testing.T) {
	s := testStore(t)
	ctx := context.Background()
	svc, target := newSvc(t, s, 1, 1)
	raw, ev := appBody("healthy", "HEALTH_STATUS", StatusNormal, nil)
	if _, err := s.ApplyAppEvent(ctx, svc, ev, raw); err != nil {
		t.Fatal(err)
	}
	opened, err := s.ApplyMonitorSample(ctx, sample(svc, target, false, "5xx", time.Now()))
	if err != nil {
		t.Fatal(err)
	}
	for range 3 {
		if _, err := s.ApplyMonitorSample(ctx, sample(svc, target, true, "2xx", time.Now())); err != nil {
			t.Fatal(err)
		}
	}
	body, err := s.EpisodeTimeline(ctx, opened.EpisodeID)
	if err != nil {
		t.Fatal(err)
	}
	points := body["monitor_points"].([]EpisodeMonitorPoint)
	if len(points) != 2 || points[0].CheckStatus != "FAILURE" || points[1].CheckStatus != "SUCCESS" {
		t.Fatalf("expected only trigger and frozen recovery sample, got %+v", points)
	}
}
