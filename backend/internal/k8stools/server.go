// Package k8stools 提供按诊断任务限制作用域的只读 Kubernetes MCP 工具。
package k8stools

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/ecakeman/alertflow/backend/internal/system"
	"github.com/google/uuid"
	"k8s.io/client-go/kubernetes"
)

const (
	toolTimeout = 10 * time.Second
	maxItems    = 200
	maxLogBytes = 64 << 10
)

type ScopeSource interface {
	DiagnosisKubernetesTargets(context.Context, uuid.UUID, uuid.UUID, int64, int64) ([]system.KubernetesToolTarget, error)
}

type Server struct {
	scope     ScopeSource
	client    kubernetes.Interface
	namespace string
	token     string
	slots     chan struct{}
}

func New(scope ScopeSource, client kubernetes.Interface, namespace, token string) *Server {
	return &Server{scope: scope, client: client, namespace: namespace, token: token, slots: make(chan struct{}, 4)}
}

type rpcRequest struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
}

type callArguments struct {
	Context struct {
		TaskID     string `json:"task_id"`
		EpisodeID  string `json:"episode_id"`
		Generation int64  `json:"execution_generation"`
		Version    int64  `json:"input_version"`
	} `json:"_context"`
	TargetID     string `json:"target_id"`
	PodName      string `json:"pod_name"`
	Container    string `json:"container"`
	Previous     bool   `json:"previous"`
	TailLines    *int64 `json:"tail_lines"`
	SinceSeconds *int64 `json:"since_seconds"`
}

type toolError struct{ code, message string }

func (e *toolError) Error() string    { return e.message }
func fail(code, message string) error { return &toolError{code: code, message: message} }

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	if s.token == "" || subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+s.token)) != 1 {
		http.Error(w, `{"error":"unauthorized"}`, http.StatusUnauthorized)
		return
	}
	if r.Method != http.MethodPost {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	var req rpcRequest
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10))
	if err := decoder.Decode(&req); err != nil {
		s.rpc(w, nil, nil, map[string]any{"code": -32700, "message": "invalid JSON-RPC request"})
		return
	}
	if err := decoder.Decode(new(any)); err != io.EOF || req.JSONRPC != "2.0" {
		s.rpc(w, req.ID, nil, map[string]any{"code": -32600, "message": "invalid JSON-RPC request"})
		return
	}
	if len(req.ID) == 0 {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	switch req.Method {
	case "initialize":
		var p struct {
			Version string `json:"protocolVersion"`
		}
		_ = json.Unmarshal(req.Params, &p)
		if p.Version != "2025-11-25" && p.Version != "2025-06-18" && p.Version != "2025-03-26" {
			s.rpc(w, req.ID, nil, map[string]any{"code": -32602, "message": "unsupported protocol version"})
			return
		}
		s.rpc(w, req.ID, map[string]any{"protocolVersion": p.Version, "capabilities": map[string]any{"tools": map[string]any{"listChanged": false}}, "serverInfo": map[string]any{"name": "alertflow-kubernetes", "version": "0.1.0"}}, nil)
	case "tools/list":
		tools := []map[string]any{}
		if s.client != nil && s.scope != nil {
			tools = catalog()
		}
		s.rpc(w, req.ID, map[string]any{"tools": tools}, nil)
	case "tools/call":
		var call struct {
			Name      string          `json:"name"`
			Arguments json.RawMessage `json:"arguments"`
		}
		if json.Unmarshal(req.Params, &call) != nil {
			s.rpc(w, req.ID, nil, map[string]any{"code": -32602, "message": "invalid tool call"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), toolTimeout)
		defer cancel()
		select {
		case s.slots <- struct{}{}:
			defer func() { <-s.slots }()
		case <-ctx.Done():
			s.toolResult(w, req.ID, nil, fail("TOOL_BUSY", "Kubernetes tool concurrency limit reached"))
			return
		}
		result, err := s.call(ctx, call.Name, call.Arguments)
		s.toolResult(w, req.ID, result, err)
	default:
		s.rpc(w, req.ID, nil, map[string]any{"code": -32601, "message": "method not found"})
	}
}

func (s *Server) rpc(w http.ResponseWriter, id json.RawMessage, result any, rpcError any) {
	if len(id) == 0 {
		id = json.RawMessage("null")
	}
	body := map[string]any{"jsonrpc": "2.0", "id": id}
	if rpcError != nil {
		body["error"] = rpcError
	} else {
		body["result"] = result
	}
	_ = json.NewEncoder(w).Encode(body)
}

func (s *Server) toolResult(w http.ResponseWriter, id json.RawMessage, result any, err error) {
	if err != nil {
		var safe *toolError
		if !errors.As(err, &safe) {
			safe = &toolError{"KUBERNETES_UNAVAILABLE", "Kubernetes evidence could not be retrieved; health is not determined by this error"}
		}
		result = map[string]any{"error_code": safe.code, "message": safe.message}
	}
	text, marshalErr := json.Marshal(result)
	if marshalErr != nil {
		text = []byte(`{"error_code":"ENCODING_ERROR"}`)
		err = marshalErr
	}
	if len(text) > 256<<10 {
		text = []byte(`{"error_code":"RESULT_LIMIT","message":"Narrow the evidence query"}`)
		err = errors.New("result limit")
	}
	s.rpc(w, id, map[string]any{"content": []map[string]any{{"type": "text", "text": string(text)}}, "isError": err != nil}, nil)
}

func catalog() []map[string]any {
	str := func(desc string) map[string]any { return map[string]any{"type": "string", "description": desc} }
	target := str("从 get_workloads 返回的 target_id")
	pod := str("从 list_pods 返回的 pod_name，仅限本目标关联 Pod")
	makeTool := func(name, desc string, props map[string]any, required []string) map[string]any {
		props["_context"] = map[string]any{"type": "object", "description": "由诊断运行时注入，模型不能填写或修改", "properties": map[string]any{
			"task_id": map[string]any{"type": "string", "format": "uuid"}, "episode_id": map[string]any{"type": "string", "format": "uuid"},
			"execution_generation": map[string]any{"type": "integer", "minimum": 1}, "input_version": map[string]any{"type": "integer", "minimum": 1},
		}, "required": []string{"task_id", "episode_id", "execution_generation", "input_version"}, "additionalProperties": false}
		required = append(required, "_context")
		return map[string]any{"name": name, "description": desc, "inputSchema": map[string]any{"type": "object", "properties": props, "required": required, "additionalProperties": false}, "annotations": map[string]any{"readOnlyHint": true, "destructiveHint": false}}
	}
	return []map[string]any{
		makeTool("get_workloads", "查询本次故障服务已配置的 Kubernetes 工作负载和当前状态；先用此工具发现可信 target_id。返回现场证据，不修改健康判定。", map[string]any{}, []string{}),
		makeTool("list_pods", "查询目标实际拥有的 Pod、容器状态和重启原因；通过 owner UID 校验关联。", map[string]any{"target_id": target}, []string{"target_id"}),
		makeTool("get_events", "查询工作负载或指定关联 Pod 的近期事件。pod_name 留空查询工作负载事件。", map[string]any{"target_id": target, "pod_name": pod}, []string{"target_id"}),
		makeTool("get_logs", "读取指定关联 Pod/容器最近的有限日志；previous=true 读取上一次容器日志（如仍可用）。", map[string]any{"target_id": target, "pod_name": pod, "container": str("list_pods 返回的容器名"), "previous": map[string]any{"type": "boolean", "default": false}, "tail_lines": map[string]any{"type": "integer", "minimum": 1, "maximum": 500, "default": 100}, "since_seconds": map[string]any{"type": "integer", "minimum": 1, "maximum": 3600, "default": 600}}, []string{"target_id", "pod_name", "container"}),
	}
}

func (s *Server) call(ctx context.Context, name string, raw json.RawMessage) (any, error) {
	if s.client == nil || s.scope == nil {
		return nil, fail("KUBERNETES_DISABLED", "Kubernetes tools are not configured")
	}
	allowed := map[string]bool{"_context": true}
	switch name {
	case "get_workloads":
	case "list_pods":
		allowed["target_id"] = true
	case "get_events":
		allowed["target_id"], allowed["pod_name"] = true, true
	case "get_logs":
		for _, key := range []string{"target_id", "pod_name", "container", "previous", "tail_lines", "since_seconds"} {
			allowed[key] = true
		}
	default:
		return nil, fail("UNKNOWN_TOOL", "Unknown Kubernetes tool")
	}
	var keys map[string]json.RawMessage
	if json.Unmarshal(raw, &keys) != nil || keys == nil {
		return nil, fail("INVALID_ARGUMENTS", "Tool arguments must be an object")
	}
	for key := range keys {
		if !allowed[key] {
			return nil, fail("INVALID_ARGUMENTS", "Unexpected tool argument: "+key)
		}
	}
	var args callArguments
	if json.Unmarshal(raw, &args) != nil {
		return nil, fail("INVALID_ARGUMENTS", "Invalid tool arguments")
	}
	taskID, err := uuid.Parse(args.Context.TaskID)
	if err != nil {
		return nil, fail("INVALID_CONTEXT", "A valid diagnosis task context is required")
	}
	episodeID, err := uuid.Parse(args.Context.EpisodeID)
	if err != nil || args.Context.Generation < 1 || args.Context.Version < 1 {
		return nil, fail("INVALID_CONTEXT", "A valid diagnosis task context is required")
	}
	targets, err := s.scope.DiagnosisKubernetesTargets(ctx, taskID, episodeID, args.Context.Generation, args.Context.Version)
	if err != nil {
		return nil, fail("TASK_NOT_VISIBLE", "The diagnosis task or execution generation is no longer authorized")
	}
	for _, t := range targets {
		if t.Config.Namespace != "" && t.Config.Namespace != s.namespace {
			return nil, fail("NAMESPACE_MISMATCH", "The service has a target outside the configured Kubernetes namespace")
		}
	}
	if len(targets) > maxItems {
		return nil, fail("RESULT_LIMIT", "Too many configured Kubernetes targets")
	}
	if name == "get_workloads" {
		return s.workloads(ctx, targets)
	}
	for _, target := range targets {
		if target.TargetID.String() == args.TargetID {
			return s.targetEvidence(ctx, name, target, args)
		}
	}
	return nil, fail("TARGET_NOT_VISIBLE", "target_id must identify an enabled Kubernetes target of this service")
}

func clipped(text string, limit int) string {
	text = strings.ToValidUTF8(text, "�")
	if len([]rune(text)) > limit {
		return string([]rune(text)[:limit]) + "…"
	}
	return text
}
