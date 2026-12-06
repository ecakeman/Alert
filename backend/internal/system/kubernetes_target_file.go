package system

import (
	"encoding/json"
	"fmt"
	"io"
	"math"
	"strings"
	"unicode/utf8"

	"gopkg.in/yaml.v3"
	"k8s.io/apimachinery/pkg/util/validation"
)

// KubernetesTargetFile is a fully validated manifest; no cluster credentials are stored in it.
type KubernetesTargetFile struct {
	Namespace string
	services  []CreateServiceInput
}

type fileService struct {
	Key       string       `yaml:"service_key"`
	Name      string       `yaml:"name"`
	Authority string       `yaml:"authority_producer_id"`
	Targets   []fileTarget `yaml:"targets"`
}

type fileTarget struct {
	Key      string `yaml:"target_key"`
	Name     string `yaml:"target_name"`
	Kind     string `yaml:"resource_kind"`
	Resource string `yaml:"resource_name"`
	Interval *int   `yaml:"interval_ms"`
	Timeout  *int   `yaml:"timeout_ms"`
	Failures *int   `yaml:"failure_threshold"`
	Recovery *int   `yaml:"recovery_threshold"`
	Required *bool  `yaml:"is_required"`
}

func ReadKubernetesTargetFile(r io.Reader) (*KubernetesTargetFile, error) {
	var doc struct {
		Namespace string        `yaml:"namespace"`
		Services  []fileService `yaml:"services"`
	}
	dec := yaml.NewDecoder(r)
	dec.KnownFields(true)
	if err := dec.Decode(&doc); err != nil {
		return nil, fmt.Errorf("invalid Kubernetes targets YAML: %w", err)
	}
	var extra yaml.Node
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, fmt.Errorf("Kubernetes targets must be a single YAML document")
	}
	if len(validation.IsDNS1123Label(doc.Namespace)) != 0 {
		return nil, fmt.Errorf("namespace must be an explicit, valid Kubernetes namespace")
	}
	if doc.Services == nil {
		return nil, fmt.Errorf("services is required; use an explicit [] to retire all file-managed targets")
	}
	out := &KubernetesTargetFile{Namespace: doc.Namespace}
	keys := make(map[string]bool)
	for _, svc := range doc.Services {
		if !validFileString(svc.Key, 100) || !validFileString(svc.Name, 200) || !validFileString(svc.Authority, 100) {
			return nil, fmt.Errorf("invalid service_key, name or authority_producer_id for service %q", svc.Key)
		}
		if keys[svc.Key] || len(svc.Targets) == 0 {
			return nil, fmt.Errorf("service %q must be unique and contain at least one target", svc.Key)
		}
		keys[svc.Key] = true
		in := CreateServiceInput{ServiceKey: svc.Key, Name: svc.Name, AuthorityProducerID: svc.Authority}
		targetKeys := make(map[string]bool)
		workloads := make(map[KubernetesTargetConfig]bool)
		for _, item := range svc.Targets {
			if item.Name == "" {
				item.Name = item.Key
			}
			if !validFileString(item.Key, 100) || !validFileString(item.Name, 200) || targetKeys[item.Key] {
				return nil, fmt.Errorf("service %q: invalid or duplicate target %q", svc.Key, item.Key)
			}
			targetKeys[item.Key] = true
			cfg := KubernetesTargetConfig{ResourceKind: item.Kind, ResourceName: item.Resource, Namespace: doc.Namespace}
			if strings.TrimSpace(item.Resource) != item.Resource || workloads[cfg] {
				return nil, fmt.Errorf("service %q: invalid or duplicate workload %s/%s", svc.Key, item.Kind, item.Resource)
			}
			workloads[cfg] = true
			raw, err := json.Marshal(cfg)
			if err != nil {
				return nil, err
			}
			t, err := normalizeTarget(TargetInput{
				TargetKey: item.Key, TargetName: item.Name, TargetType: "KUBERNETES", Config: raw,
				IntervalMS: filePositiveInt(item.Interval, 10000), TimeoutMS: filePositiveInt(item.Timeout, 3000),
				FailureThreshold: filePositiveInt(item.Failures, 3), RecoveryThreshold: filePositiveInt(item.Recovery, 2),
				Required: item.Required,
			})
			if err != nil {
				return nil, fmt.Errorf("service %q, target %q: %w", svc.Key, item.Key, err)
			}
			in.Targets = append(in.Targets, t)
		}
		out.services = append(out.services, in)
	}
	return out, nil
}

func validFileString(v string, limit int) bool {
	return v != "" && v == strings.TrimSpace(v) && utf8.RuneCountInString(v) <= limit
}

func filePositiveInt(v *int, fallback int) int {
	if v == nil {
		return fallback
	}
	if *v < 1 || *v > math.MaxInt32 { // MySQL signed INTEGER
		return -1
	}
	return *v
}
