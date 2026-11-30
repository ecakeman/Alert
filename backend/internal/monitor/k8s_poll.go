package monitor

import (
	"context"
	"log/slog"
	"sort"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
)

type k8sSampleStore interface {
	ListDueTargets(context.Context) ([]system.DueTarget, error)
	ApplyMonitorSamples(context.Context, []system.MonitorSample) (system.ApplyResult, error)
}

type k8sSampler interface {
	ProbeBatch(context.Context, []system.DueTarget) []K8sResult
}

// RunK8s 在单个调用协程中串行完成采集和落库，不为目标或 tick 启动新协程。
// 每个目标保留自己的采集间隔；下一轮从本轮处理结束后计算，慢请求不会引起补跑。
func RunK8s(ctx context.Context, store *system.Store, observer *K8sObserver, log *slog.Logger) {
	if observer == nil {
		return
	}
	ticker := time.NewTicker(200 * time.Millisecond)
	defer ticker.Stop()
	runK8sTicks(ctx, store, observer, log, ticker.C)
}

func runK8sTicks(ctx context.Context, store k8sSampleStore, sampler k8sSampler, log *slog.Logger, ticks <-chan time.Time) {
	next := make(map[uuid.UUID]time.Time)
	for {
		select {
		case <-ctx.Done():
			return
		case tick, ok := <-ticks:
			if !ok {
				return
			}
			targets, err := store.ListDueTargets(ctx)
			if err != nil {
				if log != nil {
					log.Error("list kubernetes monitor targets failed", "err", err)
				}
				continue
			}
			present := make(map[uuid.UUID]bool)
			due := make([]system.DueTarget, 0, len(targets))
			for _, target := range targets {
				if target.TargetType != "KUBERNETES" {
					continue
				}
				present[target.TargetID] = true
				if !tick.Before(next[target.TargetID]) {
					due = append(due, target)
				}
			}
			for targetID := range next {
				if !present[targetID] {
					delete(next, targetID)
				}
			}
			if len(due) == 0 {
				continue
			}
			sort.Slice(due, func(i, j int) bool {
				return due[i].TargetID.String() < due[j].TargetID.String()
			})
			results := sampler.ProbeBatch(ctx, due)
			applyK8sResults(ctx, store, results, log)
			completedAt := time.Now()
			for _, target := range due {
				next[target.TargetID] = completedAt.Add(target.Interval)
			}
		}
	}
}

// 同一 service 仅在本轮所有到期目标都有有效结果时提交。
// 不完整快照保留上次确认状态，不能用另一目标的旧 NORMAL 确认恢复。
func applyK8sResults(ctx context.Context, store k8sSampleStore, results []K8sResult, log *slog.Logger) {
	byService := make(map[uuid.UUID][]system.MonitorSample)
	unavailable := make(map[uuid.UUID]bool)
	for _, result := range results {
		if result.Err != nil {
			unavailable[result.Target.ServiceID] = true
			if log != nil {
				log.Error("kubernetes observation unavailable",
					"service_id", result.Target.ServiceID, "target_id", result.Target.TargetID, "err", result.Err)
			}
			continue
		}
		byService[result.Sample.ServiceID] = append(byService[result.Sample.ServiceID], result.Sample)
	}
	services := make([]uuid.UUID, 0, len(byService))
	for serviceID := range byService {
		services = append(services, serviceID)
	}
	sort.Slice(services, func(i, j int) bool { return services[i].String() < services[j].String() })
	for _, serviceID := range services {
		if unavailable[serviceID] {
			if log != nil {
				log.Warn("skip incomplete kubernetes service round", "service_id", serviceID)
			}
			continue
		}
		samples := byService[serviceID]
		sort.Slice(samples, func(i, j int) bool { return samples[i].TargetID.String() < samples[j].TargetID.String() })
		if _, err := store.ApplyMonitorSamples(ctx, samples); err != nil && log != nil {
			log.Error("apply kubernetes monitor batch failed", "service_id", serviceID, "err", err)
		}
	}
}
