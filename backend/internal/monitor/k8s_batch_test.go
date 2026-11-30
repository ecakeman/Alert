package monitor

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
	appsv1 "k8s.io/api/apps/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/kubernetes/fake"
	ktesting "k8s.io/client-go/testing"
)

func batchTarget(service uuid.UUID, name string, timeout time.Duration) system.DueTarget {
	return system.DueTarget{ServiceID: service, TargetID: uuid.New(), TargetType: "KUBERNETES", Config: []byte(`{"resource_kind":"Deployment","resource_name":"` + name + `"}`), Timeout: timeout, Interval: time.Second}
}

func TestK8sBatchMergesTargetsAndReadsAllPages(t *testing.T) {
	client := fake.NewSimpleClientset()
	pages := []string{}
	client.PrependReactor("list", "deployments", func(action ktesting.Action) (bool, runtime.Object, error) {
		opts := action.(interface{ GetListOptions() metav1.ListOptions }).GetListOptions()
		if opts.Limit != k8sListPageSize {
			t.Errorf("page size=%d", opts.Limit)
		}
		pages = append(pages, opts.Continue)
		dep := testDeployment(int32Ptr(3), 3, 3, 3)
		if opts.Continue == "" {
			return true, &appsv1.DeploymentList{ListMeta: metav1.ListMeta{Continue: "next-page"}, Items: []appsv1.Deployment{*dep}}, nil
		}
		dep.Name = "api"
		return true, &appsv1.DeploymentList{Items: []appsv1.Deployment{*dep}}, nil
	})
	observer := &K8sObserver{namespace: "default", client: client}
	service := uuid.New()
	results := observer.ProbeBatch(context.Background(), []system.DueTarget{batchTarget(service, "web", time.Second), batchTarget(service, "api", time.Second)})
	if len(pages) != 2 || pages[1] != "next-page" || len(results) != 2 {
		t.Fatalf("pages=%v results=%+v", pages, results)
	}
	for _, result := range results {
		if result.Err != nil || !result.Sample.Success {
			t.Fatalf("sample=%+v", result)
		}
	}
	for _, action := range client.Actions() {
		if action.GetVerb() != "list" {
			t.Fatalf("per-target request made: %s", action.GetVerb())
		}
	}
}

func TestK8sBatchLatePageFailureDoesNotProducePartialOrMissingSamples(t *testing.T) {
	for _, apiErr := range []error{errors.New("timeout"), apierrors.NewForbidden(schema.GroupResource{Group: "apps", Resource: "deployments"}, "", errors.New("denied"))} {
		client := fake.NewSimpleClientset()
		client.PrependReactor("list", "deployments", func(action ktesting.Action) (bool, runtime.Object, error) {
			opts := action.(interface{ GetListOptions() metav1.ListOptions }).GetListOptions()
			if opts.Continue == "" {
				return true, &appsv1.DeploymentList{ListMeta: metav1.ListMeta{Continue: "next"}, Items: []appsv1.Deployment{*testDeployment(int32Ptr(3), 3, 3, 3)}}, nil
			}
			return true, nil, apiErr
		})
		observer := &K8sObserver{namespace: "default", client: client}
		results := observer.ProbeBatch(context.Background(), []system.DueTarget{batchTarget(uuid.New(), "web", time.Second), batchTarget(uuid.New(), "missing", time.Second)})
		for _, result := range results {
			if result.Err == nil || result.Sample.Success || result.Sample.ErrorClass == "RESOURCE_NOT_FOUND" {
				t.Fatalf("incomplete list produced business sample: %+v", result)
			}
		}
	}
}

func TestK8sBatchPreservesTimeoutGroupsAndGenerationGate(t *testing.T) {
	dep := testDeployment(int32Ptr(3), 3, 3, 3)
	dep.Generation = 2
	dep.Status.ObservedGeneration = 1
	observer := &K8sObserver{namespace: "default", client: fake.NewSimpleClientset(dep)}
	targets := []system.DueTarget{batchTarget(uuid.New(), "web", time.Second), batchTarget(uuid.New(), "web", 2*time.Second)}
	results := observer.ProbeBatch(context.Background(), targets)
	if len(observer.client.(*fake.Clientset).Actions()) != 2 {
		t.Fatal("different timeout policies were combined")
	}
	for _, result := range results {
		if result.Err == nil {
			t.Fatalf("old status confirmed health: %+v", result)
		}
	}
	dep.Status.ObservedGeneration = 2
	if _, err := observer.client.AppsV1().Deployments("default").UpdateStatus(context.Background(), dep, metav1.UpdateOptions{}); err != nil {
		t.Fatal(err)
	}
	results = observer.ProbeBatch(context.Background(), targets[:1])
	if results[0].Err != nil || !results[0].Sample.Success {
		t.Fatalf("observed generation not admitted: %+v", results[0])
	}
}

type pollTestStore struct {
	targets []system.DueTarget
	applied chan []system.MonitorSample
	listed  chan struct{}
}

func (s *pollTestStore) ListDueTargets(context.Context) ([]system.DueTarget, error) {
	if s.listed != nil {
		s.listed <- struct{}{}
	}
	return s.targets, nil
}
func (s *pollTestStore) ApplyMonitorSamples(_ context.Context, samples []system.MonitorSample) (system.ApplyResult, error) {
	s.applied <- append([]system.MonitorSample(nil), samples...)
	return system.ApplyResult{}, nil
}

type pollSamplerFunc func(context.Context, []system.DueTarget) []K8sResult

func (f pollSamplerFunc) ProbeBatch(ctx context.Context, targets []system.DueTarget) []K8sResult {
	return f(ctx, targets)
}

func TestIncompleteServiceRoundCannotConfirmRecovery(t *testing.T) {
	service, other := uuid.New(), uuid.New()
	a, b, c := batchTarget(service, "a", time.Second), batchTarget(service, "b", time.Second), batchTarget(other, "c", time.Second)
	store := &pollTestStore{applied: make(chan []system.MonitorSample, 3)}
	applyK8sResults(context.Background(), store, []K8sResult{
		{Target: a, Sample: system.MonitorSample{ServiceID: service, TargetID: a.TargetID, Success: true}},
		{Target: b, Err: errors.New("API unavailable")},
		{Target: c, Sample: system.MonitorSample{ServiceID: other, TargetID: c.TargetID, Success: false}},
	}, nil)
	if len(store.applied) != 1 {
		t.Fatalf("incomplete service submitted %d batches", len(store.applied))
	}
	if batch := <-store.applied; len(batch) != 1 || batch[0].ServiceID != other {
		t.Fatalf("batch=%+v", batch)
	}
	applyK8sResults(context.Background(), store, []K8sResult{
		{Target: a, Sample: system.MonitorSample{ServiceID: service, TargetID: a.TargetID, Success: true}},
		{Target: b, Sample: system.MonitorSample{ServiceID: service, TargetID: b.TargetID, Success: false}},
	}, nil)
	if batch := <-store.applied; len(batch) != 2 {
		t.Fatalf("complete service was split into %d samples", len(batch))
	}
}

func TestK8sPollingRetainsIntervalsAndDoesNotOverlapRounds(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	a, b := batchTarget(uuid.New(), "a", time.Second), batchTarget(uuid.New(), "b", time.Second)
	a.Interval, b.Interval = time.Second, 10*time.Second
	httpTarget := system.DueTarget{TargetID: uuid.New(), TargetType: "HTTP"}
	store := &pollTestStore{targets: []system.DueTarget{a, b, httpTarget}, applied: make(chan []system.MonitorSample, 10), listed: make(chan struct{}, 10)}
	started := make(chan []system.DueTarget, 5)
	release := make(chan struct{}, 5)
	sampler := pollSamplerFunc(func(ctx context.Context, targets []system.DueTarget) []K8sResult {
		started <- append([]system.DueTarget(nil), targets...)
		select {
		case <-release:
		case <-ctx.Done():
			return nil
		}
		out := []K8sResult{}
		for _, target := range targets {
			out = append(out, K8sResult{Target: target, Sample: system.MonitorSample{ServiceID: target.ServiceID, TargetID: target.TargetID, Success: true}})
		}
		return out
	})
	ticks := make(chan time.Time, 5)
	done := make(chan struct{})
	go func() { defer close(done); runK8sTicks(ctx, store, sampler, nil, ticks) }()
	defer func() {
		cancel()
		select {
		case <-done:
		case <-time.After(time.Second):
			t.Error("poll loop did not cancel")
		}
	}()
	waitStart := func() []system.DueTarget {
		t.Helper()
		select {
		case targets := <-started:
			return targets
		case <-time.After(time.Second):
			t.Fatal("poll did not start")
			return nil
		}
	}
	base := time.Now()
	ticks <- base
	if targets := waitStart(); len(targets) != 2 {
		t.Fatalf("K8s dispatch included HTTP or lost target: %+v", targets)
	}
	<-store.listed
	// 请求尚未完成时到来的 tick 必须等待；完成后它已过期，不补跑。
	ticks <- base
	if len(started) != 0 {
		t.Fatal("overlapping probe started")
	}
	release <- struct{}{}
	<-store.applied
	<-store.applied
	<-store.listed
	ticks <- base.Add(2 * time.Second)
	if targets := waitStart(); len(targets) != 1 || targets[0].TargetID != a.TargetID {
		t.Fatalf("per-target interval lost: %+v", targets)
	}
	release <- struct{}{}
	<-store.applied
	ticks <- base.Add(11 * time.Second)
	if targets := waitStart(); len(targets) != 2 {
		t.Fatalf("slow target not due: %+v", targets)
	}
	release <- struct{}{}
	<-store.applied
	<-store.applied
}
