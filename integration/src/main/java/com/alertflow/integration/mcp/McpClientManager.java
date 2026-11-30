package com.alertflow.integration.mcp;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.locks.ReentrantLock;
import java.util.function.LongSupplier;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.springframework.stereotype.Component;

@Component
public class McpClientManager {
    public record Tool(String provider, String name, String description, String schemaJson) {}

    private final ObjectMapper json = new ObjectMapper();
    private final HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(2)).build();
    private final Map<String, String> upstreams = new ConcurrentHashMap<>();
    private final Map<String, String> tokens = new ConcurrentHashMap<>();
    private final Map<String, List<Tool>> catalog = new ConcurrentHashMap<>();
    private final Map<String, Long> nextRefresh = new ConcurrentHashMap<>();
    private final Map<String, ReentrantLock> refreshLocks = new ConcurrentHashMap<>();
    private final Duration refreshInterval;
    private final LongSupplier nanoTime;

    public McpClientManager() {
        this(Duration.ofSeconds(5), System::nanoTime);
        String kubernetesToken = System.getenv("ALERTFLOW_K8S_MCP_TOKEN");
        if (kubernetesToken != null && !kubernetesToken.isBlank()) {
            tokens.put("kubernetes", kubernetesToken);
        }
        String raw = System.getenv("INTEGRATION_MCP_UPSTREAMS");
        if (raw != null) {
            for (String item : raw.split(",")) {
                int eq = item.indexOf('=');
                if (eq > 0) {
                    add(item.substring(0, eq).trim(), item.substring(eq + 1).trim());
                }
            }
        }
    }

    McpClientManager(Map<String, String> endpoints, Map<String, String> upstreamTokens,
                     Duration refreshInterval, LongSupplier nanoTime) {
        this(refreshInterval, nanoTime);
        upstreamTokens.forEach((provider, token) -> {
            if (token != null && !token.isBlank()) {
                tokens.put(provider, token);
            }
        });
        endpoints.forEach(this::add);
    }

    private McpClientManager(Duration refreshInterval, LongSupplier nanoTime) {
        this.refreshInterval = refreshInterval;
        this.nanoTime = nanoTime;
    }

    public void remember(Tool tool) {
        catalog.compute(tool.provider(), (key, current) -> {
            List<Tool> updated = new ArrayList<>(current == null ? List.of() : current);
            updated.add(tool);
            return List.copyOf(updated);
        });
        upstreams.putIfAbsent(tool.provider(), "memory");
    }

    public void add(String provider, String endpoint) {
        upstreams.put(provider, endpoint);
        catalog.remove(provider);
        nextRefresh.remove(provider);
        refreshIfDue(provider);
    }

    public List<Tool> tools() {
        for (String provider : upstreams.keySet()) {
            if (catalog.getOrDefault(provider, List.of()).isEmpty()) {
                refreshIfDue(provider);
            }
        }
        List<Tool> all = new ArrayList<>();
        catalog.values().forEach(all::addAll);
        all.sort(java.util.Comparator.comparing(Tool::provider).thenComparing(Tool::name));
        return all;
    }

    public JsonNode call(String provider, String tool, JsonNode arguments) throws Exception {
        String endpoint = upstreams.get(provider);
        if (endpoint == null || "memory".equals(endpoint)) {
            throw new IllegalStateException("provider unavailable");
        }
        if (arguments == null || !arguments.isObject()) {
            throw new IllegalArgumentException("tool arguments must be an object");
        }
        ObjectNode body = request("tools/call");
        ObjectNode params = body.putObject("params");
        params.put("name", tool);
        params.set("arguments", arguments);
        return result(post(provider, body));
    }

    private void refreshIfDue(String provider) {
        if ("memory".equals(upstreams.get(provider))) {
            return;
        }
        long now = nanoTime.getAsLong();
        Long due = nextRefresh.get(provider);
        if (due != null && now - due < 0) {
            return;
        }
        ReentrantLock lock = refreshLocks.computeIfAbsent(provider, key -> new ReentrantLock());
        if (!lock.tryLock()) {
            return;
        }
        try {
            now = nanoTime.getAsLong();
            due = nextRefresh.get(provider);
            if (due != null && now - due < 0) {
                return;
            }
            nextRefresh.put(provider, now + refreshInterval.toNanos());
            ObjectNode body = request("tools/list");
            body.putObject("params");
            JsonNode response = result(post(provider, body));
            if (!response.path("tools").isArray()) {
                throw new IllegalStateException("provider returned an invalid catalog");
            }
            List<Tool> tools = new ArrayList<>();
            for (JsonNode tool : response.path("tools")) {
                if (!tool.path("name").isTextual() || tool.path("name").asText().isBlank()
                        || !tool.path("inputSchema").isObject()) {
                    throw new IllegalStateException("provider returned an invalid tool");
                }
                tools.add(new Tool(provider, tool.path("name").asText(),
                        tool.path("description").asText(""), tool.path("inputSchema").toString()));
            }
            catalog.put(provider, List.copyOf(tools));
        } catch (Exception error) {
            catalog.remove(provider);
            if (error instanceof InterruptedException) {
                Thread.currentThread().interrupt();
            }
        } finally {
            lock.unlock();
        }
    }

    private ObjectNode request(String method) {
        ObjectNode body = json.createObjectNode();
        body.put("jsonrpc", "2.0").put("id", 1).put("method", method);
        return body;
    }

    private JsonNode result(JsonNode response) {
        if (response == null || !response.isObject() || response.hasNonNull("error")
                || !response.path("result").isObject()) {
            throw new IllegalStateException("provider returned an invalid response");
        }
        return response.get("result");
    }

    private JsonNode post(String provider, ObjectNode body) throws Exception {
        // Go K8s 工具有十秒预算；网关给传输和错误响应留出余量。
        HttpRequest.Builder builder = HttpRequest.newBuilder(URI.create(upstreams.get(provider)))
                .timeout(Duration.ofSeconds(15))
                .header("content-type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(json.writeValueAsString(body)));
        String token = tokens.get(provider);
        if (token != null) {
            builder.header("Authorization", "Bearer " + token);
        }
        HttpResponse<String> response = http.send(builder.build(), HttpResponse.BodyHandlers.ofString());
        if (response.statusCode() < 200 || response.statusCode() >= 300) {
            throw new IllegalStateException("provider returned an unsuccessful HTTP status");
        }
        return json.readTree(response.body());
    }
}
