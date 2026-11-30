package k8stools

import (
	"context"
	"fmt"
	"io"
	"sort"
	"time"
	"unicode/utf8"

	"github.com/ecakeman/alertflow/backend/internal/system"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

type workload struct {
	kind     string
	name     string
	uid      types.UID
	selector *metav1.LabelSelector
	data     map[string]any
}

func (s *Server) loadWorkload(ctx context.Context, cfg system.KubernetesTargetConfig) (*workload, error) {
	w := &workload{kind: cfg.ResourceKind, name: cfg.ResourceName}
	conditions := []map[string]any{}
	switch cfg.ResourceKind {
	case "Deployment":
		dep, err := s.client.AppsV1().Deployments(s.namespace).Get(ctx, cfg.ResourceName, metav1.GetOptions{})
		if err != nil {
			return nil, err
		}
		w.uid, w.selector = dep.UID, dep.Spec.Selector
		for _, c := range dep.Status.Conditions {
			conditions = append(conditions, map[string]any{"type": c.Type, "status": c.Status, "reason": c.Reason, "message": clipped(c.Message, 512), "last_transition_time": c.LastTransitionTime})
		}
		w.data = map[string]any{"desired": desired(dep.Spec.Replicas), "ready": dep.Status.ReadyReplicas, "available": dep.Status.AvailableReplicas, "updated": dep.Status.UpdatedReplicas, "generation": dep.Generation, "observed_generation": dep.Status.ObservedGeneration, "paused": dep.Spec.Paused, "containers": containerConfigs(dep.Spec.Template.Spec)}
	case "StatefulSet":
		sts, err := s.client.AppsV1().StatefulSets(s.namespace).Get(ctx, cfg.ResourceName, metav1.GetOptions{})
		if err != nil {
			return nil, err
		}
		w.uid, w.selector = sts.UID, sts.Spec.Selector
		for _, c := range sts.Status.Conditions {
			conditions = append(conditions, map[string]any{"type": c.Type, "status": c.Status, "reason": c.Reason, "message": clipped(c.Message, 512), "last_transition_time": c.LastTransitionTime})
		}
		w.data = map[string]any{"desired": desired(sts.Spec.Replicas), "ready": sts.Status.ReadyReplicas, "available": sts.Status.AvailableReplicas, "updated": sts.Status.UpdatedReplicas, "generation": sts.Generation, "observed_generation": sts.Status.ObservedGeneration, "current_revision": sts.Status.CurrentRevision, "update_revision": sts.Status.UpdateRevision, "update_strategy": sts.Spec.UpdateStrategy.Type, "containers": containerConfigs(sts.Spec.Template.Spec)}
	default:
		return nil, fail("INVALID_TARGET", "Unsupported workload type")
	}
	w.data["kind"], w.data["name"], w.data["namespace"], w.data["uid"] = w.kind, w.name, s.namespace, w.uid
	w.data["conditions"] = conditions
	return w, nil
}

func desired(replicas *int32) int32 {
	if replicas == nil {
		return 1
	}
	return *replicas
}

func containerConfigs(spec corev1.PodSpec) []map[string]any {
	out := []map[string]any{}
	for _, group := range []struct {
		kind       string
		containers []corev1.Container
	}{{"container", spec.Containers}, {"init_container", spec.InitContainers}} {
		for _, c := range group.containers {
			out = append(out, map[string]any{"name": c.Name, "kind": group.kind, "image": c.Image, "resources": c.Resources, "readiness_probe": safeProbe(c.ReadinessProbe), "liveness_probe": safeProbe(c.LivenessProbe), "startup_probe": safeProbe(c.StartupProbe)})
		}
	}
	return out
}

func safeProbe(probe *corev1.Probe) any {
	if probe == nil {
		return nil
	}
	p := map[string]any{"initial_delay_seconds": probe.InitialDelaySeconds, "period_seconds": probe.PeriodSeconds, "timeout_seconds": probe.TimeoutSeconds, "failure_threshold": probe.FailureThreshold, "success_threshold": probe.SuccessThreshold}
	switch {
	case probe.HTTPGet != nil:
		p["type"], p["path"], p["port"], p["scheme"] = "http", probe.HTTPGet.Path, probe.HTTPGet.Port.String(), probe.HTTPGet.Scheme
	case probe.TCPSocket != nil:
		p["type"], p["port"] = "tcp", probe.TCPSocket.Port.String()
	case probe.GRPC != nil:
		p["type"], p["port"] = "grpc", probe.GRPC.Port
	case probe.Exec != nil:
		p["type"] = "exec"
	}
	return p
}

func (s *Server) workloads(ctx context.Context, targets []system.KubernetesToolTarget) (any, error) {
	out := []map[string]any{}
	for _, target := range targets {
		item := map[string]any{"target_id": target.TargetID, "target_key": target.TargetKey, "namespace": s.namespace, "kind": target.Config.ResourceKind, "name": target.Config.ResourceName}
		w, err := s.loadWorkload(ctx, target.Config)
		if apierrors.IsNotFound(err) {
			item["found"], item["error_code"] = false, "RESOURCE_NOT_FOUND"
		} else if err != nil {
			return nil, err
		} else {
			item["found"], item["workload"] = true, w.data
		}
		out = append(out, item)
	}
	return map[string]any{"observed_at": time.Now().UTC(), "source": "kubernetes", "workloads": out}, nil
}

func controller(meta metav1.Object, kind string, uid types.UID) bool {
	if uid == "" {
		return false
	}
	for _, ref := range meta.GetOwnerReferences() {
		if ref.Controller != nil && *ref.Controller && ref.Kind == kind && ref.UID == uid {
			return true
		}
	}
	return false
}

func (s *Server) ownedPods(ctx context.Context, w *workload) ([]corev1.Pod, error) {
	if w.uid == "" || w.selector == nil {
		return nil, fail("INVALID_OWNER", "Workload has no verifiable UID/selector")
	}
	selector, err := metav1.LabelSelectorAsSelector(w.selector)
	if err != nil {
		return nil, fail("INVALID_OWNER", "Workload selector is invalid")
	}
	owners := map[types.UID]bool{}
	if w.kind == "Deployment" {
		replicas, err := s.client.AppsV1().ReplicaSets(s.namespace).List(ctx, metav1.ListOptions{LabelSelector: selector.String(), Limit: maxItems})
		if err != nil {
			return nil, err
		}
		if replicas.Continue != "" || len(replicas.Items) > maxItems {
			return nil, fail("RESULT_LIMIT", "Too many ReplicaSets for a bounded evidence query")
		}
		for i := range replicas.Items {
			rs := &replicas.Items[i]
			if controller(rs, "Deployment", w.uid) {
				owners[rs.UID] = true
			}
		}
	}
	pods, err := s.client.CoreV1().Pods(s.namespace).List(ctx, metav1.ListOptions{LabelSelector: selector.String(), Limit: maxItems})
	if err != nil {
		return nil, err
	}
	if pods.Continue != "" || len(pods.Items) > maxItems {
		return nil, fail("RESULT_LIMIT", "Too many Pods for a bounded evidence query")
	}
	out := []corev1.Pod{}
	for _, pod := range pods.Items {
		owned := w.kind == "StatefulSet" && controller(&pod, "StatefulSet", w.uid)
		if w.kind == "Deployment" {
			for uid := range owners {
				if controller(&pod, "ReplicaSet", uid) {
					owned = true
					break
				}
			}
		}
		if owned {
			out = append(out, pod)
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out, nil
}

func (s *Server) ownedPod(ctx context.Context, w *workload, name string) (*corev1.Pod, error) {
	if name == "" {
		return nil, fail("INVALID_ARGUMENTS", "pod_name is required")
	}
	pod, err := s.client.CoreV1().Pods(s.namespace).Get(ctx, name, metav1.GetOptions{})
	if err != nil {
		return nil, err
	}
	if w.kind == "StatefulSet" && controller(pod, "StatefulSet", w.uid) {
		return pod, nil
	}
	if w.kind == "Deployment" {
		for _, ref := range pod.OwnerReferences {
			if ref.Controller == nil || !*ref.Controller || ref.Kind != "ReplicaSet" || ref.UID == "" {
				continue
			}
			rs, err := s.client.AppsV1().ReplicaSets(s.namespace).Get(ctx, ref.Name, metav1.GetOptions{})
			if err != nil {
				return nil, err
			}
			if rs.UID == ref.UID && controller(rs, "Deployment", w.uid) {
				return pod, nil
			}
		}
	}
	return nil, fail("POD_NOT_VISIBLE", "Pod is not owned by this configured workload")
}

func podSummary(pod corev1.Pod) map[string]any {
	conditions := []map[string]any{}
	for _, c := range pod.Status.Conditions {
		conditions = append(conditions, map[string]any{"type": c.Type, "status": c.Status, "reason": c.Reason, "message": clipped(c.Message, 512), "last_transition_time": c.LastTransitionTime})
	}
	statuses := []map[string]any{}
	for _, group := range []struct {
		kind  string
		items []corev1.ContainerStatus
	}{{"container", pod.Status.ContainerStatuses}, {"init_container", pod.Status.InitContainerStatuses}} {
		for _, c := range group.items {
			statuses = append(statuses, map[string]any{"name": c.Name, "kind": group.kind, "ready": c.Ready, "started": c.Started, "restart_count": c.RestartCount, "state": stateSummary(c.State), "last_termination": stateSummary(c.LastTerminationState)})
		}
	}
	return map[string]any{"pod_name": pod.Name, "uid": pod.UID, "namespace": pod.Namespace, "node_name": pod.Spec.NodeName, "phase": pod.Status.Phase, "reason": pod.Status.Reason, "deletion_timestamp": pod.DeletionTimestamp, "conditions": conditions, "containers": containerConfigs(pod.Spec), "container_statuses": statuses}
}

func stateSummary(state corev1.ContainerState) any {
	if state.Waiting != nil {
		return map[string]any{"state": "waiting", "reason": state.Waiting.Reason, "message": clipped(state.Waiting.Message, 512)}
	}
	if state.Terminated != nil {
		return map[string]any{"state": "terminated", "reason": state.Terminated.Reason, "exit_code": state.Terminated.ExitCode, "signal": state.Terminated.Signal, "started_at": state.Terminated.StartedAt, "finished_at": state.Terminated.FinishedAt}
	}
	if state.Running != nil {
		return map[string]any{"state": "running", "started_at": state.Running.StartedAt}
	}
	return nil
}

func (s *Server) targetEvidence(ctx context.Context, name string, target system.KubernetesToolTarget, args callArguments) (any, error) {
	w, err := s.loadWorkload(ctx, target.Config)
	if err != nil {
		return nil, err
	}
	result := map[string]any{"target_id": target.TargetID, "namespace": s.namespace, "kind": w.kind, "name": w.name, "observed_at": time.Now().UTC(), "source": "kubernetes"}
	switch name {
	case "list_pods":
		pods, err := s.ownedPods(ctx, w)
		if err != nil {
			return nil, err
		}
		items := []map[string]any{}
		for _, pod := range pods {
			items = append(items, podSummary(pod))
		}
		result["pods"] = items
	case "get_events":
		uid := w.uid
		if args.PodName != "" {
			pod, err := s.ownedPod(ctx, w, args.PodName)
			if err != nil {
				return nil, err
			}
			uid = pod.UID
			result["pod_name"] = pod.Name
		}
		if uid == "" {
			return nil, fail("INVALID_OWNER", "Cannot query events without a verified object UID")
		}
		events, err := s.client.CoreV1().Events(s.namespace).List(ctx, metav1.ListOptions{FieldSelector: "involvedObject.uid=" + string(uid), Limit: maxItems})
		if err != nil {
			return nil, err
		}
		if events.Continue != "" || len(events.Items) > maxItems {
			return nil, fail("RESULT_LIMIT", "Too many events; narrow the query to one Pod")
		}
		sort.Slice(events.Items, func(i, j int) bool { return eventTime(events.Items[i]).After(eventTime(events.Items[j])) })
		items := []map[string]any{}
		for _, event := range events.Items {
			if event.InvolvedObject.UID != uid {
				continue
			}
			items = append(items, map[string]any{"type": event.Type, "reason": event.Reason, "message": clipped(event.Message, 2048), "count": event.Count, "last_observed_at": eventTime(event)})
		}
		result["events"] = items
	case "get_logs":
		return s.logs(ctx, w, args, result)
	default:
		return nil, fmt.Errorf("unsupported evidence tool")
	}
	return result, nil
}

func eventTime(event corev1.Event) time.Time {
	if event.Series != nil && !event.Series.LastObservedTime.IsZero() {
		return event.Series.LastObservedTime.Time
	}
	if !event.LastTimestamp.IsZero() {
		return event.LastTimestamp.Time
	}
	if !event.EventTime.IsZero() {
		return event.EventTime.Time
	}
	return event.CreationTimestamp.Time
}

func (s *Server) logs(ctx context.Context, w *workload, args callArguments, result map[string]any) (any, error) {
	tail, since := int64(100), int64(600)
	if args.TailLines != nil {
		tail = *args.TailLines
	}
	if args.SinceSeconds != nil {
		since = *args.SinceSeconds
	}
	if args.Container == "" || tail < 1 || tail > 500 || since < 1 || since > 3600 {
		return nil, fail("INVALID_ARGUMENTS", "container is required; tail_lines must be 1..500 and since_seconds 1..3600")
	}
	pod, err := s.ownedPod(ctx, w, args.PodName)
	if err != nil {
		return nil, err
	}
	found := false
	for _, containers := range [][]corev1.Container{pod.Spec.Containers, pod.Spec.InitContainers} {
		for _, c := range containers {
			if c.Name == args.Container {
				found = true
			}
		}
	}
	if !found {
		return nil, fail("CONTAINER_NOT_VISIBLE", "Container must belong to the selected Pod")
	}
	limit := int64(maxLogBytes + 1)
	stream, err := s.client.CoreV1().Pods(s.namespace).GetLogs(pod.Name, &corev1.PodLogOptions{Container: args.Container, Previous: args.Previous, TailLines: &tail, SinceSeconds: &since, LimitBytes: &limit, Timestamps: true}).Stream(ctx)
	if err != nil {
		return nil, err
	}
	defer stream.Close()
	data, err := io.ReadAll(io.LimitReader(stream, maxLogBytes+1))
	if err != nil {
		return nil, err
	}
	// 日志 API 按名称寻址且不支持 UID 前置条件；同名 Pod 重建时丢弃本次结果，
	// 避免把新实例的日志标记为先前已验证实例的证据。
	current, err := s.ownedPod(ctx, w, pod.Name)
	if err != nil || current.UID != pod.UID {
		return nil, fail("RESOURCE_CHANGED", "Pod changed while reading logs; discover the current Pod and retry")
	}
	truncated := len(data) > maxLogBytes
	if truncated {
		data = data[:maxLogBytes]
		for len(data) > 0 && !utf8.Valid(data) {
			data = data[:len(data)-1]
		}
	}
	result["pod_name"], result["pod_uid"], result["container"], result["previous"] = pod.Name, pod.UID, args.Container, args.Previous
	result["tail_lines"], result["since_seconds"], result["byte_limit"], result["truncated"], result["text"] = tail, since, maxLogBytes, truncated, string(data)
	return result, nil
}
