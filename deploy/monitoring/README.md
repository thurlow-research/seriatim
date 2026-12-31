# Monitoring a Seriatim node

The sidecar writes `seriatim_node.prom` into `SERIATIM_NODE_METRICS_TEXTFILE_DIR`. The host's
`node_exporter` (`windows_exporter` on Windows) serves it through its textfile collector. The
sidecar opens no port for this. The families are listed in
[TD-slice-4d §3](../../docs/design/TD-slice-4d.md).

## Scrape config

Label each Seriatim node's exporter target `seriatim="node"`. A node whose exporter reads the
wrong directory has no Seriatim sample at all, and `SeriatimNodeMissing` can only find it by
this label.

```yaml
scrape_configs:
  - job_name: nodes
    static_configs:
      - targets: ["<node>:<exporter port>"]
        labels:
          seriatim: node
```

## Alerts

[`seriatim-alerts.yml`](seriatim-alerts.yml) holds the starter rules. Load it with `rule_files`.

## Dashboard panels

Filter each panel by `instance`. Every metric name starts with `seriatim_node_`.

| Panel | Query |
|---|---|
| Health | `seriatim_node_up`, `seriatim_node_starting`, `seriatim_node_admin_offline`, `seriatim_node_ollama_reachable`, `seriatim_node_exposure` |
| File age | `time() - seriatim_node_metrics_timestamp_seconds` |
| Requests by status | `sum by (instance, kind, status) (rate(seriatim_node_requests_total[5m]))` |
| Results, `unknown` included | `sum by (instance, result) (rate(seriatim_node_request_results_total[5m]))` |
| Errors by code | `sum by (instance, error_code) (rate(seriatim_node_errors_total[5m]))` |
| Admissions and drains | `sum by (instance, result) (rate(seriatim_node_admissions_total[5m]))`, `sum by (instance, cause) (rate(seriatim_node_drains_total[5m]))` |
| Latency, 95th percentile | `histogram_quantile(0.95, sum by (instance, model, le) (rate(seriatim_node_request_duration_seconds_bucket[5m])))` |
| First byte, 95th percentile | `histogram_quantile(0.95, sum by (instance, model, le) (rate(seriatim_node_time_to_first_byte_seconds_bucket[5m])))` |
| Tokens by model | `sum by (instance, model, direction) (rate(seriatim_node_model_tokens_total[5m]))` |
| Slots | `seriatim_node_slots` |
| Capacity | `seriatim_node_capacity_usable_bytes`, `seriatim_node_device_memory_bytes`, `time() - seriatim_node_capacity_measured_timestamp_seconds` |
| Models resident | `seriatim_node_model_resident`, `seriatim_node_model_residents_unlabelled`, `seriatim_node_model_resident_bytes`, `seriatim_node_model_size_bytes`, `seriatim_node_model_context_length` |
| Model loads | `sum by (instance, model) (increase(seriatim_node_model_loads_total[1h]))` |

A figure the node can't measure is left out of the file, so its query returns nothing rather than 0.
In the Models resident panel, `seriatim_node_model_resident` lists each loaded model that has a
label, even when it reports no size or context length. `seriatim_node_model_residents_unlabelled`
counts the loaded models the file cannot name.
