package monitor

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"sort"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
	appsv1 "k8s.io/api/apps/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"
)

// K8sObserver 按资源类型和超时批量 List 工作负载。
// 不使用 Informer / Watch；每轮结果只用于本轮采样。
type K8sObserver struct {
	namespace string
	client    kubernetes.Interface
	initErr   error
}

// NewK8sObserver 使用明确配置的 kubeconfig 或集群内 ServiceAccount。初始化失败时保留错误，
// 采样会返回观察器错误而不是伪造业务故障。
func NewK8sObserver(enabled bool, namespace, kubeconfig, kubeContext string, log *slog.Logger) *K8sObserver {
	if !enabled {
		return nil
	}
	if namespace == "" {
		namespace = "default"
	}
	o := &K8sObserver{namespace: namespace}
	cfg, err := observerConfig(kubeconfig, kubeContext)
	if err == nil {
		o.client, err = kubernetes.NewForConfig(cfg)
	}
	if err != nil {
		o.initErr = fmt.Errorf("kubernetes client: %w", err)
		if log != nil {
			log.Error("kubernetes observer unavailable", "namespace", namespace, "err", err)
		}
	}
	return o
}

func observerConfig(path, kubeContext string) (*rest.Config, error) {
	if path == "" {
		if kubeContext != "" {
			return nil, fmt.Errorf("ALERTFLOW_K8S_CONTEXT requires ALERTFLOW_K8S_KUBECONFIG")
		}
		return rest.InClusterConfig()
	}
	rules := &clientcmd.ClientConfigLoadingRules{ExplicitPath: path}
	raw, err := rules.Load()
	if err != nil {
		return nil, err
	}
	return clientcmd.NewNonInteractiveClientConfig(*raw, kubeContext, &clientcmd.ConfigOverrides{}, rules).ClientConfig()
}

// KubernetesClient 供只读诊断工具复用观察器的集群身份和命名空间。
func (o *K8sObserver) KubernetesClient() (kubernetes.Interface, string, error) {
	if o == nil {
		return nil, "", errors.New("kubernetes observer is disabled")
	}
	if o.initErr != nil {
		return nil, o.namespace, o.initErr
	}
	if o.client == nil {
		return nil, o.namespace, errors.New("kubernetes observer is not initialized")
	}
	return o.client, o.namespace, nil
}

// evidenceCondition 是 raw_result 中保留的重要 condition。
type evidenceCondition struct {
	Type   string `json:"type"`
	Status string `json:"status"`
	Reason string `json:"reason,omitempty"`
}

// k8sEvidence 是写入 raw_result 的精简证据，不包含完整对象。
type k8sEvidence struct {
	Kind               string              `json:"kind"`
	Name               string              `json:"name"`
	Namespace          string              `json:"namespace"`
	UID                string              `json:"uid,omitempty"`
	Generation         int64               `json:"generation"`
	ObservedGeneration int64               `json:"observed_generation"`
	Desired            int32               `json:"desired"`
	Ready              int32               `json:"ready"`
	Available          int32               `json:"available"`
	Updated            int32               `json:"updated"`
	Conditions         []evidenceCondition `json:"conditions"`
	ObservedAt         time.Time           `json:"observed_at"`
}

// K8sResult 区分有效业务采样与本轮不能确定的观察结果。
// Err 非空时禁止将 Sample 写成成功或失败采样。
type K8sResult struct {
	Target system.DueTarget
	Sample system.MonitorSample
	Err    error
}

type k8sGroupKey struct {
	kind    string
	timeout time.Duration
}

const k8sListPageSize int64 = 500

// Probe 保留单目标调用入口；运行时调度使用 ProbeBatch 合并请求。
func (o *K8sObserver) Probe(ctx context.Context, target system.DueTarget) (system.MonitorSample, error) {
	result := o.ProbeBatch(ctx, []system.DueTarget{target})[0]
	return result.Sample, result.Err
}

// ProbeBatch 将到期目标按 kind 和 timeout 合并；namespace 由观察器固定。
// 每个组完整读取同一 List 的所有页后才产生采样，失败不会产生部分业务结果。
func (o *K8sObserver) ProbeBatch(ctx context.Context, targets []system.DueTarget) []K8sResult {
	results := make([]K8sResult, len(targets))
	_, _, initErr := o.KubernetesClient()
	groups := make(map[k8sGroupKey][]int)
	configs := make([]system.KubernetesTargetConfig, len(targets))
	for i, target := range targets {
		results[i].Target = target
		results[i].Sample = system.MonitorSample{ServiceID: target.ServiceID, TargetID: target.TargetID}
		if initErr != nil {
			results[i].Err = initErr
			continue
		}
		if target.TargetType != "KUBERNETES" {
			results[i].Err = fmt.Errorf("unsupported batch target type %q", target.TargetType)
			continue
		}
		cfg, err := system.ParseKubernetesTargetConfig(target.Config)
		if err != nil {
			results[i].Err = fmt.Errorf("invalid kubernetes target config: %w", err)
			continue
		}
		if cfg.Namespace != "" && cfg.Namespace != o.namespace {
			results[i].Err = fmt.Errorf("target namespace %s is outside the configured namespace %s", cfg.Namespace, o.namespace)
			continue
		}
		configs[i] = cfg
		key := k8sGroupKey{kind: cfg.ResourceKind, timeout: target.Timeout}
		groups[key] = append(groups[key], i)
	}
	keys := make([]k8sGroupKey, 0, len(groups))
	for key := range groups {
		keys = append(keys, key)
	}
	sort.Slice(keys, func(i, j int) bool {
		if keys[i].kind != keys[j].kind {
			return keys[i].kind < keys[j].kind
		}
		return keys[i].timeout < keys[j].timeout
	})
	for _, key := range keys {
		observedAt := time.Now().UTC()
		evidence, err := o.listGroup(ctx, key, observedAt)
		for _, i := range groups[key] {
			results[i].Sample.ObservedAt = observedAt
			if err != nil {
				results[i].Err = err
				continue
			}
			cfg := configs[i]
			ev, exists := evidence[cfg.ResourceName]
			if !exists {
				results[i].Sample = resourceMissingSample(results[i].Sample, cfg, o.namespace)
				continue
			}
			// 控制器尚未处理新 spec 时，旧的副本/失败状态不能用于确认异常或恢复。
			if ev.Generation > ev.ObservedGeneration {
				results[i].Err = fmt.Errorf("kubernetes %s/%s awaiting observed generation: current=%d observed=%d",
					cfg.ResourceKind, cfg.ResourceName, ev.Generation, ev.ObservedGeneration)
				continue
			}
			results[i].Sample = sampleFromEvidence(results[i].Sample, ev)
		}
	}
	return results
}

func (o *K8sObserver) listGroup(ctx context.Context, key k8sGroupKey, observedAt time.Time) (map[string]k8sEvidence, error) {
	callCtx := ctx
	if key.timeout > 0 {
		var cancel context.CancelFunc
		callCtx, cancel = context.WithTimeout(ctx, key.timeout)
		defer cancel()
	}
	evidence := make(map[string]k8sEvidence)
	options := metav1.ListOptions{Limit: k8sListPageSize}
	for {
		var next string
		var err error
		switch key.kind {
		case "Deployment":
			var objects *appsv1.DeploymentList
			objects, err = o.client.AppsV1().Deployments(o.namespace).List(callCtx, options)
			if err == nil {
				for i := range objects.Items {
					ev := EvaluateDeployment(&objects.Items[i], observedAt)
					evidence[ev.Name] = ev
				}
				next = objects.Continue
			}
		case "StatefulSet":
			var objects *appsv1.StatefulSetList
			objects, err = o.client.AppsV1().StatefulSets(o.namespace).List(callCtx, options)
			if err == nil {
				for i := range objects.Items {
					ev := EvaluateStatefulSet(&objects.Items[i], observedAt)
					evidence[ev.Name] = ev
				}
				next = objects.Continue
			}
		default:
			return nil, fmt.Errorf("unsupported kubernetes resource_kind %q", key.kind)
		}
		if err != nil {
			return nil, fmt.Errorf("kubernetes list %s in namespace %s: %w", key.kind, o.namespace, err)
		}
		if next == "" {
			return evidence, nil
		}
		if next == options.Continue {
			return nil, fmt.Errorf("kubernetes list %s returned a repeated continuation token", key.kind)
		}
		options.Continue = next
	}
}

func resourceMissingSample(sample system.MonitorSample, cfg system.KubernetesTargetConfig, namespace string) system.MonitorSample {
	ev := k8sEvidence{
		Kind: cfg.ResourceKind, Name: cfg.ResourceName, Namespace: namespace,
		Conditions: []evidenceCondition{}, ObservedAt: sample.ObservedAt,
	}
	sample.Success = false
	sample.StatusClass = "unhealthy"
	sample.ErrorClass = "RESOURCE_NOT_FOUND"
	sample.Raw = mustEvidenceJSON(ev)
	sample.StateFingerprint = fingerprint(ev, false, "RESOURCE_NOT_FOUND")
	return sample
}

func sampleFromEvidence(sample system.MonitorSample, ev k8sEvidence) system.MonitorSample {
	healthy, errorClass, statusClass := classifyEvidence(ev)
	sample.Success = healthy
	sample.StatusClass = statusClass
	sample.ErrorClass = errorClass
	sample.Raw = mustEvidenceJSON(ev)
	sample.StateFingerprint = fingerprint(ev, healthy, errorClass)
	return sample
}

func mustEvidenceJSON(ev k8sEvidence) []byte {
	if ev.Conditions == nil {
		ev.Conditions = []evidenceCondition{}
	}
	raw, _ := json.Marshal(ev)
	return raw
}

// EvaluateDeployment 判定 Deployment 健康状态，并返回诊断证据。
func EvaluateDeployment(dep *appsv1.Deployment, observedAt time.Time) k8sEvidence {
	desired := int32(1)
	if dep.Spec.Replicas != nil {
		desired = *dep.Spec.Replicas
	}
	ev := k8sEvidence{
		Kind: "Deployment", Name: dep.Name, Namespace: dep.Namespace, UID: string(dep.UID),
		Generation: dep.Generation, ObservedGeneration: dep.Status.ObservedGeneration, Desired: desired,
		Ready: dep.Status.ReadyReplicas, Available: dep.Status.AvailableReplicas,
		Updated: dep.Status.UpdatedReplicas, ObservedAt: observedAt,
	}
	for _, cond := range dep.Status.Conditions {
		ev.Conditions = append(ev.Conditions, evidenceCondition{
			Type: string(cond.Type), Status: string(cond.Status), Reason: cond.Reason,
		})
	}
	return ev
}

// EvaluateStatefulSet 判定 StatefulSet 健康状态，不比较 updatedReplicas。
func EvaluateStatefulSet(sts *appsv1.StatefulSet, observedAt time.Time) k8sEvidence {
	desired := int32(1)
	if sts.Spec.Replicas != nil {
		desired = *sts.Spec.Replicas
	}
	ev := k8sEvidence{
		Kind: "StatefulSet", Name: sts.Name, Namespace: sts.Namespace, UID: string(sts.UID),
		Generation: sts.Generation, ObservedGeneration: sts.Status.ObservedGeneration, Desired: desired,
		Ready: sts.Status.ReadyReplicas, Available: sts.Status.AvailableReplicas,
		Updated: sts.Status.UpdatedReplicas, ObservedAt: observedAt,
	}
	for _, cond := range sts.Status.Conditions {
		ev.Conditions = append(ev.Conditions, evidenceCondition{
			Type: string(cond.Type), Status: string(cond.Status), Reason: cond.Reason,
		})
	}
	return ev
}

// classifyEvidence 把证据归一化为健康判定与诊断字段。
func classifyEvidence(ev k8sEvidence) (healthy bool, errorClass, statusClass string) {
	// desired==0（主动缩容到 0）不算异常，优先于 ProgressDeadlineExceeded 判定。
	if ev.Desired == 0 {
		return true, "", "healthy"
	}
	if ev.Kind == "Deployment" && progressDeadlineExceeded(ev.Conditions) {
		return false, "PROGRESS_DEADLINE_EXCEEDED", "unhealthy"
	}
	if ev.Kind == "StatefulSet" {
		if ev.Ready >= ev.Desired {
			return true, "", "healthy"
		}
		return false, "REPLICAS_UNAVAILABLE", "unhealthy"
	}
	if ev.Available >= ev.Desired {
		return true, "", "healthy"
	}
	return false, "REPLICAS_UNAVAILABLE", "unhealthy"
}

func progressDeadlineExceeded(conditions []evidenceCondition) bool {
	for _, cond := range conditions {
		if cond.Type == "Progressing" && cond.Status == "False" && cond.Reason == "ProgressDeadlineExceeded" {
			return true
		}
	}
	return false
}

// fingerprint 计算稳定状态指纹：排除 resourceVersion/UID/时间戳/labels 等高频字段。
func fingerprint(ev k8sEvidence, healthy bool, errorClass string) string {
	conds := append([]evidenceCondition(nil), ev.Conditions...)
	sort.Slice(conds, func(i, j int) bool { return conds[i].Type < conds[j].Type })
	body, _ := json.Marshal(struct {
		Kind       string              `json:"kind"`
		Name       string              `json:"name"`
		Desired    int32               `json:"desired"`
		Ready      int32               `json:"ready"`
		Available  int32               `json:"available"`
		Updated    int32               `json:"updated"`
		Healthy    bool                `json:"healthy"`
		ErrorClass string              `json:"error_class"`
		Conditions []evidenceCondition `json:"conditions"`
	}{ev.Kind, ev.Name, ev.Desired, ev.Ready, ev.Available, ev.Updated, healthy, errorClass, conds})
	sum := sha256.Sum256(body)
	return hex.EncodeToString(sum[:])
}
