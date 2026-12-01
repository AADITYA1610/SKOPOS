import { useCallback, useEffect, useRef, useState } from "react";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
import { useAnalysis } from "../context/AnalysisContext";
import { api } from "../api/client";
import "./LiveStreamPage.css";

const MEASUREMENTS = [
  [25.4, 62],
  [25.8, null],
  [85, 63],
  [26.1, 120],
  [null, 64],
  [26, 61],
  [25.7, 60],
  [25.9, 62],
  [26.2, 63],
  [26.4, 64],
  [26.1, 62],
  [25.8, 61],
];

function waitForNextReading(signal) {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }

    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    };

    const timer = setTimeout(finish, 2000);
    signal.addEventListener("abort", finish, { once: true });
  });
}

function getErrorMessage(error) {
  const detail = error.response?.data?.detail;

  if (error.response?.status === 401) {
    return "Your session expired or is no longer valid. Sign in to manage API integrations.";
  }

  if (typeof detail === "string") return detail;

  if (Array.isArray(detail)) {
    return detail.map((item) => item.msg).join("; ");
  }

  if (error.code === "ECONNABORTED") {
    return "The backend request timed out. Check that FastAPI is running.";
  }

  if (!error.response && error instanceof Error) return error.message;

  return "Could not reach the stream API. Check the backend terminal.";
}

function displayValue(value, unit) {
  return value == null ? "Missing" : `${value} ${unit}`;
}

function describeFlag(flag) {
  if (flag.type === "missing_measurement") {
    return `Missing ${flag.field}`;
  }

  if (flag.type === "outside_demo_range") {
    return `${flag.field} outside range`;
  }

  return "Repeated event identity";
}

function LiveStreamPage() {
  const [source, setSource] = useState("demo");
  const [running, setRunning] = useState(false);
  const [status, setStatus] = useState("Ready");
  const [session, setSession] = useState(null);
  const [error, setError] = useState("");
  const controllerRef = useRef(null);

  useEffect(() => {
    if (!running) return undefined;

    const controller = new AbortController();
    controllerRef.current = controller;

    const { signal } = controller;
    const requestOptions = { signal, timeout: 10000 };

    async function runDemo() {
      try {
        setStatus("Connecting");

        const created = await api.post(
          "/streams/sessions",
          {
            name: "Skopos browser demo",
            source_type: "simulated",
            window_size: 10,
          },
          requestOptions
        );

        if (signal.aborted) return;

        const sessionId = created.data.session_id;
        setSession(created.data);
        setStatus("Running");

        const events = [];

        MEASUREMENTS.forEach(([temperature, humidity], index) => {
          const event = {
            event_id: `reading-${String(index + 1).padStart(3, "0")}`,
            sensor_id: "sensor-A",
            temperature,
            humidity,
          };

          events.push(event);

          if (index === 2) {
            events.push({ ...event, duplicate: true });
          }
        });

        let previousTimestamp = null;

        for (let index = 0; index < events.length; index += 1) {
          if (signal.aborted) return;

          const event = events[index];
          const timestamp = event.duplicate
            ? previousTimestamp
            : new Date().toISOString();

          previousTimestamp = timestamp;

          await api.post(
            `/streams/sessions/${sessionId}/readings`,
            {
              event_id: event.event_id,
              timestamp,
              sensor_id: event.sensor_id,
              temperature: event.temperature,
              humidity: event.humidity,
            },
            requestOptions
          );

          if (signal.aborted) return;

          const latest = await api.get(
            `/streams/sessions/${sessionId}`,
            requestOptions
          );

          if (signal.aborted) return;

          setSession(latest.data);

          if (index < events.length - 1) {
            await waitForNextReading(signal);
          }
        }

        if (!signal.aborted) {
          setStatus("Completed");
          setRunning(false);
        }
      } catch (requestError) {
        if (!signal.aborted) {
          setError(getErrorMessage(requestError));
          setStatus("Error");
          setRunning(false);
        }
      }
    }

    runDemo();

    return () => {
      controller.abort();

      if (controllerRef.current === controller) {
        controllerRef.current = null;
      }
    };
  }, [running]);

  function startDemo() {
    setError("");
    setSession(null);
    setStatus("Connecting");
    setRunning(true);
  }

  function stopDemo() {
    controllerRef.current?.abort();
    setRunning(false);
    setStatus("Stopped");
  }

  const quality = session?.quality_summary;
  const readings = session?.readings ?? [];

  const missingCount = Object.values(
    quality?.missing_counts ?? {}
  ).reduce((total, count) => total + count, 0);

  const rangeCount = Object.values(
    quality?.out_of_range_counts ?? {}
  ).reduce((total, count) => total + count, 0);

  // Arrival numbers remain distinct even when event IDs repeat.
  const chartData = readings.map((reading, index) => ({
    ...reading,
    arrival: session.total_received - readings.length + index + 1,
  }));

  const sources = [
    { id: "demo", label: "Demo stream", detail: "Available" },
    { id: "api", label: "REST API", detail: "Available" },
    { id: "sensor", label: "Sensor", detail: "Planned" },
  ];

  return (
    <main className="page stream-page">
      <header className="page__intro">
        <h1 className="page__title">Live Stream</h1>
        <p className="page__subtitle">
          Receive successive readings and inspect recent data quality from a
          demo or configured API source.
        </p>
      </header>

      <section className="card section">
        <h2 className="card__title">Connect a data source</h2>

        <div className="stream-sources">
          {sources.map((item) => (
            <button
              key={item.id}
              type="button"
              className={`stream-source ${
                source === item.id ? "stream-source--selected" : ""
              }`}
              aria-pressed={source === item.id}
              disabled={running}
              onClick={() => setSource(item.id)}
            >
              <strong>{item.label}</strong>
              <span>{item.detail}</span>
            </button>
          ))}
        </div>

        {source === "demo" ? (
          <>
            <p className="stream-description">
              Simulated environmental readings arrive every two seconds.
              The demo includes missing measurements, range violations,
              and a repeated event. No physical sensor is connected.
            </p>

            <div className="stream-controls">
              <button
                type="button"
                className="btn btn--primary"
                disabled={running}
                onClick={startDemo}
              >
                {session ? "Start new demo" : "Start demo"}
              </button>

              <button
                type="button"
                className="btn btn--ghost"
                disabled={!running}
                onClick={stopDemo}
              >
                Stop demo
              </button>

              <span role="status" className="stream-status">
                {status}
              </span>
            </div>
          </>
        ) : source === "api" ? (
          <ApiIntegrationManager />
        ) : (
          <p className="stream-description">
            Sensor connection is planned. Devices or gateways will send
            readings to a configured ingestion URL. Select Demo stream or API
            to try an available source.
          </p>
        )}

        {error && (
          <p role="alert" className="stream-error">
            {error}
          </p>
        )}
      </section>

      {session ? (
        <>
          <div className="stream-metrics">
            <Metric label="Total received" value={session.total_received} />
            <Metric label="Recent window" value={`${readings.length} / 10`} />
            <Metric
              label="Completeness"
              value={
                quality?.completeness_percentage == null
                  ? "—"
                  : `${quality.completeness_percentage}%`
              }
            />
            <Metric label="Missing measurements" value={missingCount} />
            <Metric label="Range violations" value={rangeCount} />
            <Metric
              label="Extra duplicate records"
              value={quality?.duplicate_extra_records ?? 0}
            />
          </div>

          {readings.length > 0 && (
            <section className="card section">
              <h2 className="card__title">Live measurement charts</h2>
              <p className="stream-description">
                Horizontal axis: arrival number. Missing measurements
                create gaps. Dashed lines show the monitoring limits.
                Values outside those limits remain visible.
              </p>

              <div
                style={{
                  display: "grid",
                  gridTemplateColumns:
                    "repeat(auto-fit, minmax(min(100%, 340px), 1fr))",
                  gap: "24px",
                }}
              >
                <MeasurementChart
                  data={chartData}
                  field="temperature"
                  title="Temperature (°C)"
                  unit="°C"
                  color="#22c9ed"
                  limits={quality?.demo_ranges?.temperature}
                />

                <MeasurementChart
                  data={chartData}
                  field="humidity"
                  title="Humidity (%)"
                  unit="%"
                  color="#a78bfa"
                  limits={quality?.demo_ranges?.humidity}
                />
              </div>
            </section>
          )}

          <section className="card section">
            <h2 className="card__title">Recent readings</h2>
            <p className="stream-description">
              Oldest to newest arrival. Original values are preserved.
              Quality counts describe this window, not the full history.
            </p>

            <div className="stream-table-wrap">
              <table className="stream-table">
                <thead>
                  <tr>
                    <th>Event</th>
                    <th>Sensor</th>
                    <th>Measurement time</th>
                    <th>Temperature</th>
                    <th>Humidity</th>
                    <th>Checks</th>
                  </tr>
                </thead>

                <tbody>
                  {readings.map((reading, index) => {
                    const issue = quality?.issues?.find(
                      (item) =>
                        item.event_id === reading.event_id &&
                        item.sensor_id === reading.sensor_id &&
                        item.received_at === reading.received_at
                    );

                    return (
                      <tr key={`${reading.received_at}-${index}`}>
                        <td>{reading.event_id}</td>
                        <td>{reading.sensor_id}</td>
                        <td>
                          {new Date(reading.timestamp).toLocaleTimeString()}
                        </td>
                        <td>{displayValue(reading.temperature, "°C")}</td>
                        <td>{displayValue(reading.humidity, "%")}</td>
                        <td>
                          {issue
                            ? issue.flags.map(describeFlag).join("; ")
                            : "No rule violations"}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {!readings.length && <p>Waiting for the first reading.</p>}
          </section>

          <p className="stream-footnote">
            Demo temperature range: −20°C to 60°C. Humidity range: 0% to
            100%. These are rule checks, not drift detection. Sessions
            currently use temporary backend memory. Leaving this page
            stops the browser sender; it does not delete the session.
          </p>
        </>
      ) : (
        <p className="stream-description">
          Start a demo to see readings and quality summaries here.
        </p>
      )}
    </main>
  );
}

function MeasurementChart({ data, field, title, unit, color, limits }) {
  return (
    <div style={{ minWidth: 0 }}>
      <h3 style={{ color: "#e5edf6", marginBottom: "16px" }}>
        {title}
      </h3>

      <div
        role="img"
        aria-label={`${title} by arrival number; exact values appear in the readings table`}
        style={{ width: "100%", height: "280px" }}
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart
            data={data}
            margin={{ top: 20, right: 20, bottom: 20, left: 0 }}
          >
            <CartesianGrid stroke="#334155" strokeDasharray="3 3" />

            <XAxis
              dataKey="arrival"
              stroke="#a5b5c9"
              label={{
                value: "Arrival number",
                position: "insideBottom",
                offset: -12,
                fill: "#a5b5c9",
              }}
            />

            <YAxis stroke="#a5b5c9" domain={["auto", "auto"]} />

            <Tooltip
              filterNull={false}
              contentStyle={{
                backgroundColor: "#101b2b",
                border: "1px solid #475569",
                borderRadius: "8px",
                color: "#e5edf6",
              }}
              labelFormatter={(arrival) => `Arrival ${arrival}`}
              formatter={(value) => [
                value == null ? "Missing" : `${value} ${unit}`,
                title,
              ]}
            />

            {limits && (
              <>
                <ReferenceLine
                  y={limits.min}
                  stroke="#fbbf24"
                  strokeDasharray="5 5"
                  ifOverflow="extendDomain"
                />
                <ReferenceLine
                  y={limits.max}
                  stroke="#fbbf24"
                  strokeDasharray="5 5"
                  ifOverflow="extendDomain"
                />
              </>
            )}

            <Line
              type="linear"
              dataKey={field}
              stroke={color}
              strokeWidth={2}
              dot={{ r: 4 }}
              activeDot={{ r: 6 }}
              connectNulls={false}
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

function Metric({ label, value }) {
  return (
    <div className="card stream-metric">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}

function ApiIntegrationManager() {
  const { isAuthenticated, ready } = useAuth();
  const { setFile } = useAnalysis();
  const navigate = useNavigate();
  const location = useLocation();
  const [integrations, setIntegrations] = useState([]);
  const [active, setActive] = useState(null);
  const [streamSession, setStreamSession] = useState(null);
  const [integrationAudit, setIntegrationAudit] = useState(null);
  const [dataset, setDataset] = useState(null);
  const [datasetIntegrationId, setDatasetIntegrationId] = useState(null);
  const [formError, setFormError] = useState("");
  const [notice, setNotice] = useState("");
  const [testResult, setTestResult] = useState(null);
  const [editingId, setEditingId] = useState(null);
  const [form, setForm] = useState({
    name: "",
    url: "",
    interval_seconds: "30",
    method: "GET",
    collection_format: "records",
    collection_path: "",
    timestamp_strategy: "source",
    timestamp_unit: "auto",
    source_timezone: "",
    timezone_path: "",
    event_id_strategy: "source",
    auth_mode: "none",
    credential: "",
    header_name: "X-API-Key",
    key_location: "header",
    key_name: "api_key",
    request_headers: "{}",
    query_params: "{}",
    request_body: "",
    required_fields: "[]",
    event_id_path: "id",
    timestamp_path: "timestamp",
    source_id_path: "",
    measurement_paths: '{"value":"value"}',
    attribute_paths: "{}",
    preprocessing_enabled: false,
    preprocessing_fields: "{}",
    frequency_seconds: "",
    aggregation: "mean",
    interpolation: "none",
    interpolation_limit: "1",
  });

  const loadIntegrations = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const { data } = await api.get("/integrations");
      setIntegrations(data);
      setActive((current) => {
        const latest = current && data.find(
          (item) => item.integration_id === current.integration_id
        );
        if (latest?.enabled) return latest;
        return data.find((item) => item.enabled) ?? null;
      });
      setFormError("");
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }, [isAuthenticated]);

  useEffect(() => {
    if (ready && isAuthenticated) {
      loadIntegrations();
    } else if (ready) {
      setIntegrations([]);
      setActive(null);
      setStreamSession(null);
      setIntegrationAudit(null);
      setDataset(null);
      setDatasetIntegrationId(null);
    }
  }, [ready, isAuthenticated, loadIntegrations]);

  useEffect(() => {
    if (!isAuthenticated || !integrations.some((integration) => integration.enabled)) {
      return undefined;
    }

    let cancelled = false;
    let timer;
    const refresh = async () => {
      await loadIntegrations();
      if (!cancelled) timer = setTimeout(refresh, 5000);
    };
    timer = setTimeout(refresh, 5000);

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isAuthenticated, integrations, loadIntegrations]);

  const activeSessionId = active?.stream_session_id;
  useEffect(() => {
    if (!isAuthenticated || !activeSessionId) {
      setStreamSession(null);
      return undefined;
    }

    let cancelled = false;
    let timer;
    async function refresh() {
      try {
        const { data } = await api.get(
          `/streams/sessions/${activeSessionId}`
        );
        if (!cancelled) setStreamSession(data);
      } catch (requestError) {
        if (!cancelled) setFormError(getErrorMessage(requestError));
      } finally {
        if (!cancelled) timer = setTimeout(refresh, 2000);
      }
    }

    refresh();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isAuthenticated, activeSessionId]);

  useEffect(() => {
    if (!isAuthenticated || !active?.integration_id) {
      setIntegrationAudit(null);
      return undefined;
    }

    let cancelled = false;
    let timer;
    async function refreshAudit() {
      try {
        const { data } = await api.get(
          `/integrations/${active.integration_id}/events?limit=20`
        );
        if (!cancelled) setIntegrationAudit(data);
      } catch (requestError) {
        if (!cancelled) setFormError(getErrorMessage(requestError));
      } finally {
        if (!cancelled) timer = setTimeout(refreshAudit, 5000);
      }
    }

    refreshAudit();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isAuthenticated, active?.integration_id]);

  useEffect(() => {
    if (!isAuthenticated || !active?.integration_id) {
      setDataset(null);
      setDatasetIntegrationId(null);
      return undefined;
    }

    let cancelled = false;
    let timer;
    async function refreshDataset() {
      try {
        const { data } = await api.get(
          `/integrations/${active.integration_id}/dataset?limit=200`
        );
        if (!cancelled) {
          setDataset(data);
          setDatasetIntegrationId(active.integration_id);
        }
      } catch (requestError) {
        if (!cancelled) setFormError(getErrorMessage(requestError));
      } finally {
        if (!cancelled) timer = setTimeout(refreshDataset, 5000);
      }
    }

    refreshDataset();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [isAuthenticated, active?.integration_id]);

  function updateField(event) {
    const { name, value } = event.target;
    setForm((current) => ({ ...current, [name]: value }));
  }

  function buildConfig() {
    const parseJson = (value, label, expectedType) => {
      let parsed;
      try {
        parsed = JSON.parse(value);
      } catch {
        throw new Error(`${label} must be valid JSON.`);
      }
      if (expectedType === "object" && (!parsed || typeof parsed !== "object" || Array.isArray(parsed))) {
        throw new Error(`${label} must be a JSON object.`);
      }
      if (expectedType === "array" && !Array.isArray(parsed)) {
        throw new Error(`${label} must be a JSON array.`);
      }
      return parsed;
    };
    let measurementPaths;
    let attributePaths;
    let requestHeaders;
    let queryParams;
    let requestBody;
    let requiredFields;
    let preprocessingFields;
    try {
      measurementPaths = parseJson(form.measurement_paths, "Measurement mappings", "object");
      attributePaths = parseJson(form.attribute_paths, "Attribute mappings", "object");
      requestHeaders = parseJson(form.request_headers, "Request headers", "object");
      queryParams = parseJson(form.query_params, "Query parameters", "object");
      requiredFields = parseJson(form.required_fields, "Required fields", "array");
      preprocessingFields = parseJson(form.preprocessing_fields, "Preprocessing rules", "object");
      requestBody = form.request_body.trim()
        ? JSON.parse(form.request_body)
        : null;
    } catch (parseError) {
      throw new Error(parseError.message);
    }

    return {
      name: form.name,
      url: form.url,
      method: form.method,
      collection_format: form.collection_format,
      request_headers: requestHeaders,
      query_params: queryParams,
      request_body: requestBody,
      interval_seconds: Number(form.interval_seconds),
      collection_path: form.collection_path,
      source_timezone: form.source_timezone || null,
      timezone_path: form.timezone_path || null,
      timestamp_unit: form.timestamp_unit,
      auth: {
        mode: form.auth_mode,
        credential: form.auth_mode === "none" ? null : form.credential,
        header_name: form.header_name,
        key_location: form.key_location,
        key_name: form.key_name,
      },
      mapping: {
        event_id_path: form.event_id_strategy === "source" ? form.event_id_path : null,
        event_id_strategy: form.event_id_strategy,
        timestamp_path: form.timestamp_strategy === "source" ? form.timestamp_path : null,
        timestamp_strategy: form.timestamp_strategy,
        source_id_path: form.source_id_path || null,
        required_fields: requiredFields,
        measurement_paths: measurementPaths,
        attribute_paths: attributePaths,
      },
      preprocessing: {
        enabled: form.preprocessing_enabled,
        fields: preprocessingFields,
      },
      time_series: {
        frequency_seconds: form.frequency_seconds
          ? Number(form.frequency_seconds)
          : null,
        aggregation: form.aggregation,
        interpolation: form.interpolation,
        interpolation_limit: Number(form.interpolation_limit),
      },
    };
  }

  async function testConnection(event) {
    event.preventDefault();
    setFormError("");
    setNotice("");
    try {
      const { data } = await api.post("/integrations/test", buildConfig());
      setTestResult(data);
      setNotice(
        `Connection succeeded: ${data.event_count} record(s) fetched; `
        + `${data.normalized_events.length} normalized successfully.`
      );
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  async function saveIntegration(event) {
    event.preventDefault();
    setFormError("");
    setNotice("");
    try {
      const config = buildConfig();
      if (editingId) {
        await api.put(`/integrations/${editingId}`, config);
        setNotice("Integration updated.");
      } else {
        await api.post("/integrations", config);
        setNotice("Integration saved.");
      }
      setEditingId(null);
      setForm((current) => ({ ...current, credential: "" }));
      setTestResult(null);
      await loadIntegrations();
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  function editIntegration(integration) {
    setEditingId(integration.integration_id);
    setForm({
      name: integration.name,
      url: integration.url,
      interval_seconds: String(integration.interval_seconds),
      method: integration.method || "GET",
      collection_format: integration.collection_format || "records",
      collection_path: integration.collection_path,
      timestamp_strategy: integration.mapping.timestamp_strategy || "source",
      timestamp_unit: integration.timestamp_unit || "auto",
      source_timezone: integration.source_timezone || "",
      timezone_path: integration.timezone_path || "",
      event_id_strategy: integration.mapping.event_id_strategy || "source",
      auth_mode: integration.auth.mode,
      credential: "",
      header_name: integration.auth.header_name,
      key_location: integration.auth.key_location || "header",
      key_name: integration.auth.key_name || "api_key",
      request_headers: "{}",
      query_params: "{}",
      request_body: "",
      required_fields: JSON.stringify(integration.mapping.required_fields || [], null, 2),
      event_id_path: integration.mapping.event_id_path,
      timestamp_path: integration.mapping.timestamp_path,
      source_id_path: integration.mapping.source_id_path || "",
      measurement_paths: JSON.stringify(integration.mapping.measurement_paths, null, 2),
      attribute_paths: JSON.stringify(integration.mapping.attribute_paths, null, 2),
      preprocessing_enabled: Boolean(integration.preprocessing?.enabled),
      preprocessing_fields: JSON.stringify(integration.preprocessing?.fields || {}, null, 2),
      frequency_seconds: integration.time_series?.frequency_seconds
        ? String(integration.time_series.frequency_seconds)
        : "",
      aggregation: integration.time_series?.aggregation || "mean",
      interpolation: integration.time_series?.interpolation || "none",
      interpolation_limit: String(integration.time_series?.interpolation_limit || 1),
    });
    setFormError("");
    setNotice([
      integration.auth.credential_configured
        ? "Enter the external API credential again before saving."
        : "",
      integration.request_configured
        ? "Re-enter any private request headers, query parameters, or body before saving."
        : "",
    ].filter(Boolean).join(" "));
    setTestResult(null);
  }

  async function toggleIntegration(integration) {
    setFormError("");
    try {
      const action = integration.enabled ? "stop" : "start";
      const { data } = await api.post(
        `/integrations/${integration.integration_id}/${action}`
      );
      if (data.enabled) setActive(data);
      else if (active?.integration_id === data.integration_id) setActive(null);
      await loadIntegrations();
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  async function removeIntegration(integration) {
    setFormError("");
    try {
      await api.delete(`/integrations/${integration.integration_id}`);
      if (active?.integration_id === integration.integration_id) setActive(null);
      if (editingId === integration.integration_id) setEditingId(null);
      await loadIntegrations();
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  async function downloadDataset(integration, format = "csv") {
    setFormError("");
    try {
      const { data } = await api.get(
        `/integrations/${integration.integration_id}/export`,
        {
          params: { format, view: "processed" },
          responseType: "blob",
        }
      );
      const url = URL.createObjectURL(data);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${integration.name.replace(/[^A-Za-z0-9_-]+/g, "-")}-processed.${format}`;
      link.click();
      URL.revokeObjectURL(url);
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  async function sendDatasetToAnalyze(integration) {
    setFormError("");
    try {
      const { data } = await api.get(
        `/integrations/${integration.integration_id}/export`,
        {
          params: { format: "csv", view: "processed" },
          responseType: "blob",
        }
      );
      setFile(new File([data], `${integration.name}-processed.csv`, {
        type: "text/csv",
      }));
      navigate("/analyze");
    } catch (requestError) {
      setFormError(getErrorMessage(requestError));
    }
  }

  if (!ready) {
    return (
      <div className="integration-manager">
        <p role="status" className="stream-description">
          Checking your sign-in…
        </p>
      </div>
    );
  }

  if (!isAuthenticated) {
    return (
      <div className="integration-manager">
        <div className="card section">
          <h3 className="card__title">Sign in to manage REST API integrations</h3>
          <p className="stream-description">
            API integrations are private to your account. Sign in or create an
            account to configure, test, and save a connector.
          </p>
          {formError && <p role="alert" className="stream-error">{formError}</p>}
          <div className="stream-controls">
            <Link
              to="/login"
              state={{ from: { pathname: location.pathname } }}
              className="btn btn--primary"
            >
              Sign in
            </Link>
            <Link
              to="/register"
              state={{ from: { pathname: location.pathname } }}
              className="btn btn--ghost"
            >
              Create account
            </Link>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="integration-manager">
      <p className="stream-description">
        Connect multiple JSON REST APIs. Configure a JSON collection path and
        map each source event into SKOPOS fields. Polling runs on the backend.
        Your SCOPOS sign-in protects this configuration; the Authentication
        selector below controls credentials sent to the external API.
      </p>

      <form className="integration-form" onSubmit={saveIntegration}>
        <h3>{editingId ? "Edit API integration" : "Add an API integration"}</h3>
        <div className="integration-form__grid">
          <label>
            Name
            <input name="name" value={form.name} onChange={updateField} required maxLength={100} />
          </label>
          <label>
            Endpoint URL
            <input name="url" type="url" value={form.url} onChange={updateField} required />
          </label>
          <label>
            HTTP method
            <select name="method" value={form.method} onChange={updateField}>
              <option value="GET">GET</option>
              <option value="POST">POST</option>
            </select>
          </label>
          <label>
            Poll interval (seconds)
            <input
              name="interval_seconds"
              type="number"
              min="5"
              max="3600"
              value={form.interval_seconds}
              onChange={updateField}
              required
            />
          </label>
          <label>
            JSON collection path
            <input
              name="collection_path"
              value={form.collection_path}
              onChange={updateField}
              placeholder="data.items"
            />
          </label>
          <label>
            Collection format
            <select
              name="collection_format"
              value={form.collection_format}
              onChange={updateField}
            >
              <option value="records">Array of records</option>
              <option value="columnar">Parallel time-series arrays</option>
            </select>
          </label>
          <label>
            Authentication
            <select name="auth_mode" value={form.auth_mode} onChange={updateField}>
              <option value="none">None</option>
              <option value="bearer">Bearer token</option>
              <option value="api_key">API key</option>
            </select>
          </label>
          {form.auth_mode === "api_key" && (
            <>
              <label>
                API key location
                <select name="key_location" value={form.key_location} onChange={updateField}>
                  <option value="header">Header</option>
                  <option value="query">Query parameter</option>
                </select>
              </label>
              <label>
                API key {form.key_location === "header" ? "header" : "parameter"} name
                <input
                  name={form.key_location === "header" ? "header_name" : "key_name"}
                  value={form.key_location === "header" ? form.header_name : form.key_name}
                  onChange={updateField}
                />
              </label>
            </>
          )}
          {form.auth_mode !== "none" && (
            <label>
              {form.auth_mode === "bearer" ? "Bearer token" : "API key"}
              <input
                name="credential"
                type="password"
                value={form.credential}
                onChange={updateField}
                autoComplete="new-password"
                required
              />
            </label>
          )}
          {form.method === "POST" && (
            <label className="integration-form__wide">
              JSON request body
              <textarea name="request_body" value={form.request_body} onChange={updateField} rows={3} />
            </label>
          )}
          <label className="integration-form__wide">
            Additional request headers (JSON object)
            <textarea name="request_headers" value={form.request_headers} onChange={updateField} rows={2} />
          </label>
          <label className="integration-form__wide">
            Query parameters (JSON object)
            <textarea name="query_params" value={form.query_params} onChange={updateField} rows={2} />
          </label>
          <label>
            Event ID strategy
            <select name="event_id_strategy" value={form.event_id_strategy} onChange={updateField}>
              <option value="source">Use source field</option>
              <option value="content_hash">Content hash</option>
            </select>
          </label>
          {form.event_id_strategy === "source" && (
            <label>
              Event ID path
              <input name="event_id_path" value={form.event_id_path} onChange={updateField} required />
            </label>
          )}
          <label>
            Timestamp strategy
            <select name="timestamp_strategy" value={form.timestamp_strategy} onChange={updateField}>
              <option value="source">Use source timestamp</option>
              <option value="ingestion">Use ingestion time</option>
            </select>
          </label>
          {form.timestamp_strategy === "source" && (
            <label>
              Timestamp path
              <input name="timestamp_path" value={form.timestamp_path} onChange={updateField} required />
            </label>
          )}
          <label>
            Numeric timestamp unit
            <select name="timestamp_unit" value={form.timestamp_unit} onChange={updateField}>
              <option value="auto">Auto-detect seconds/milliseconds</option>
              <option value="seconds">Unix seconds</option>
              <option value="milliseconds">Unix milliseconds</option>
            </select>
          </label>
          <label>
            Source timezone (IANA, for naive times)
            <input name="source_timezone" value={form.source_timezone} onChange={updateField} placeholder="America/Denver" />
          </label>
          <label>
            Timezone metadata path (optional)
            <input name="timezone_path" value={form.timezone_path} onChange={updateField} placeholder="timezone" />
          </label>
          <label>
            Source ID path (optional)
            <input name="source_id_path" value={form.source_id_path} onChange={updateField} />
          </label>
          <label className="integration-form__wide">
            Required source field paths (JSON array)
            <textarea name="required_fields" value={form.required_fields} onChange={updateField} rows={2} />
          </label>
          <label className="integration-form__wide">
            Measurement mappings (JSON: SKOPOS name → source path)
            <textarea
              name="measurement_paths"
              value={form.measurement_paths}
              onChange={updateField}
              rows={3}
              spellCheck="false"
            />
          </label>
          <label className="integration-form__wide">
            Attribute mappings (JSON: SKOPOS name → source path)
            <textarea
              name="attribute_paths"
              value={form.attribute_paths}
              onChange={updateField}
              rows={3}
              spellCheck="false"
            />
          </label>
          <label>
            Automatic preprocessing
            <input
              name="preprocessing_enabled"
              type="checkbox"
              checked={form.preprocessing_enabled}
              onChange={(event) => setForm((current) => ({
                ...current,
                preprocessing_enabled: event.target.checked,
              }))}
            />
          </label>
          <label className="integration-form__wide">
            Per-field preprocessing rules (JSON object)
            <textarea
              name="preprocessing_fields"
              value={form.preprocessing_fields}
              onChange={updateField}
              rows={5}
              spellCheck="false"
              placeholder={'{"temperature":{"value_type":"numeric","missing_strategy":"rolling_mean","outlier_method":"range","minimum":-50,"maximum":60,"outlier_action":"flag"}}'}
            />
          </label>
          <label>
            Expected sample interval (seconds)
            <input
              name="frequency_seconds"
              type="number"
              min="1"
              value={form.frequency_seconds}
              onChange={updateField}
              placeholder="1800"
            />
          </label>
          <label>
            Resampling aggregation
            <select name="aggregation" value={form.aggregation} onChange={updateField}>
              {["mean", "median", "sum", "min", "max", "last"].map((method) => (
                <option key={method} value={method}>{method}</option>
              ))}
            </select>
          </label>
          <label>
            Gap interpolation
            <select name="interpolation" value={form.interpolation} onChange={updateField}>
              <option value="none">Leave gaps missing</option>
              <option value="forward_fill">Forward-fill from past only</option>
            </select>
          </label>
          {form.interpolation === "forward_fill" && (
            <label>
              Maximum consecutive gaps to fill
              <input
                name="interpolation_limit"
                type="number"
                min="1"
                max="1000"
                value={form.interpolation_limit}
                onChange={updateField}
              />
            </label>
          )}
        </div>
        <div className="stream-controls">
          <button type="submit" className="btn btn--primary">
            {editingId ? "Save changes" : "Save integration"}
          </button>
          <button type="button" className="btn btn--ghost" onClick={testConnection}>
            Test connection
          </button>
          {editingId && (
            <button
              type="button"
              className="btn btn--ghost"
              onClick={() => {
                setEditingId(null);
                setFormError("");
                setNotice("");
              }}
            >
              Cancel edit
            </button>
          )}
        </div>
      </form>

      {formError && <p role="alert" className="stream-error">{formError}</p>}
      {notice && <p role="status" className="stream-status">{notice}</p>}
      {testResult && (
        <div className="integration-preview">
          <details>
            <summary>Raw API response preview</summary>
            <pre>{JSON.stringify(testResult.raw_response_preview, null, 2)}</pre>
          </details>
          <details>
            <summary>Extracted records</summary>
            <pre>{JSON.stringify(testResult.extracted_records, null, 2)}</pre>
          </details>
          <details open>
            <summary>Normalized records and mapping results</summary>
            <pre>{JSON.stringify(testResult.normalized_events, null, 2)}</pre>
          </details>
          {testResult.mapping_errors?.length > 0 && (
            <div className="stream-error">
              <p>{testResult.mapping_errors.length} record(s) could not be mapped:</p>
              <ul>
                {testResult.mapping_errors.map((item) => (
                  <li key={`${item.index}-${item.error}`}>
                    Record {item.index + 1}: {item.error}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      <section className="integration-list">
        <h3>Configured API sources</h3>
        {integrations.length ? integrations.map((integration) => (
          <article className="integration-item" key={integration.integration_id}>
            <div>
              <strong>{integration.name}</strong>
              <span>{integration.url}</span>
              <span>
                {integration.status}
                {integration.last_success
                  ? ` · Last success ${new Date(integration.last_success).toLocaleTimeString()}`
                  : ""}
              </span>
              {integration.last_error && (
                <span className="integration-item__error">{integration.last_error}</span>
              )}
              <span>
                Fetched {integration.fetched_records ?? 0}
                {" · "}new {integration.newly_ingested_records ?? 0}
                {" · "}duplicates {integration.duplicate_records ?? 0}
                {" · "}quarantined {integration.quarantined_records ?? 0}
                {integration.quality?.raw_score != null
                  ? ` · quality ${integration.quality.raw_score}% raw / ${integration.quality.processed_score}% processed`
                  : ""}
              </span>
              <span>
                Persistent dataset: {dataset?.total_records ?? 0} observations
                {dataset?.time_series?.missing_interval_count
                  ? ` · ${dataset.time_series.missing_interval_count} missing time interval(s)`
                  : ""}
              </span>
              {Object.keys(integration.schema || {}).length > 0 && (
                <span>Current schema: {JSON.stringify(integration.schema)}</span>
              )}
            </div>
            <div className="integration-item__actions">
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => downloadDataset(integration, "csv")}
                disabled={
                  !integration.newly_ingested_records
                  && !(datasetIntegrationId === integration.integration_id
                    && dataset?.total_records)
                }
              >
                Export CSV
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => downloadDataset(integration, "parquet")}
                disabled={
                  !integration.newly_ingested_records
                  && !(datasetIntegrationId === integration.integration_id
                    && dataset?.total_records)
                }
              >
                Export Parquet
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => sendDatasetToAnalyze(integration)}
                disabled={
                  !integration.newly_ingested_records
                  && !(datasetIntegrationId === integration.integration_id
                    && dataset?.total_records)
                }
              >
                Analyze cleaned dataset
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => toggleIntegration(integration)}
              >
                {integration.enabled ? "Stop" : "Start"}
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => editIntegration(integration)}
                disabled={integration.enabled}
              >
                Edit
              </button>
              <button
                type="button"
                className="btn btn--ghost btn--small"
                onClick={() => removeIntegration(integration)}
              >
                Remove
              </button>
            </div>
          </article>
        )) : (
          <p className="stream-description">No API integrations configured yet.</p>
        )}
      </section>

      {active && streamSession && (
        <section className="card section">
          <h3 className="card__title">{active.name} · Live events</h3>
          <div className="stream-metrics">
            <Metric label="Fetched" value={integrationAudit?.metrics?.fetched_records ?? 0} />
            <Metric label="New records" value={integrationAudit?.metrics?.newly_ingested_records ?? 0} />
            <Metric label="Duplicates" value={integrationAudit?.metrics?.duplicate_records ?? 0} />
            <Metric label="Processed" value={integrationAudit?.metrics?.processed_records ?? 0} />
            <Metric label="Missing values" value={integrationAudit?.metrics?.missing_values ?? 0} />
            <Metric label="Invalid values" value={integrationAudit?.metrics?.invalid_values ?? 0} />
            <Metric label="Outliers" value={integrationAudit?.metrics?.outliers ?? 0} />
            <Metric label="Quarantined" value={integrationAudit?.metrics?.quarantined_records ?? 0} />
            <Metric label="Recent window" value={streamSession.window_count} />
            <Metric
              label="Raw / processed quality"
              value={
                integrationAudit?.metrics?.quality?.raw_score == null
                  ? "—"
                  : `${integrationAudit.metrics.quality.raw_score}% / ${integrationAudit.metrics.quality.processed_score}%`
              }
            />
            <Metric
              label="Processing latency"
              value={
                integrationAudit?.metrics?.processing_latency_ms == null
                  ? "—"
                  : `${integrationAudit.metrics.processing_latency_ms.toFixed(1)} ms`
              }
            />
          </div>
          <GenericMeasurementsChart readings={streamSession.readings ?? []} />
          <QualityTrendChart events={integrationAudit?.metrics_history ?? []} />
          <PersistentDatasetTables dataset={dataset} />
          <GenericEventTable readings={streamSession.readings ?? []} />
          {dataset?.distribution_changes?.length > 0 && (
            <div className="stream-error" role="status">
              Distribution shift detected:{" "}
              {dataset.distribution_changes.map((change) =>
                `${change.source_id}.${change.field}`
              ).join(", ")}
            </div>
          )}
          {dataset?.schema_changes?.length > 0 && (
            <details className="integration-audit">
              <summary>Schema changes ({dataset.schema_changes.length})</summary>
              <ul>
                {dataset.schema_changes.map((change, index) => (
                  <li key={`${change.event_id}-${change.field}-${index}`}>
                    {change.type}: {change.section}.{change.field}
                    {change.from ? ` (${change.from} → ${change.to})` : ""}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {integrationAudit?.events?.length > 0 && (
            <details className="integration-audit">
              <summary>Raw and processed audit trail (latest {integrationAudit.events.length})</summary>
              {[...integrationAudit.events].reverse().map((entry) => (
                <article key={entry.record_id}>
                  <strong>
                    {entry.event_id} · {entry.duplicate ? "duplicate" : "new"}
                    {entry.normalized_event?.quarantined ? " · quarantined" : ""}
                  </strong>
                  <pre>{JSON.stringify({
                    raw: entry.raw_event,
                    normalized: entry.normalized_event?.measurements,
                    processed: entry.processed_event?.measurements,
                    transformations: entry.transformations,
                    quality: entry.quality,
                  }, null, 2)}</pre>
                </article>
              ))}
            </details>
          )}
        </section>
      )}
    </div>
  );
}

function GenericEventTable({ readings }) {
  if (!readings.length) return <p>Waiting for the first API event.</p>;
  const measurementNames = [...new Set(
    readings.flatMap((reading) => Object.keys(reading.measurements ?? {}))
  )];
  const attributeNames = [...new Set(
    readings.flatMap((reading) => Object.keys(reading.attributes ?? {}))
  )];

  return (
    <div className="stream-table-wrap">
      <table className="stream-table">
        <thead>
          <tr>
            <th>Event</th>
            <th>Source</th>
            <th>Timestamp</th>
            {measurementNames.map((name) => (
              <th key={`m-${name}`}>{name} (raw → processed)</th>
            ))}
            {attributeNames.map((name) => <th key={`a-${name}`}>{name}</th>)}
          </tr>
        </thead>
        <tbody>
          {[...readings].reverse().map((reading, index) => (
            <tr key={`${reading.received_at}-${index}`}>
              <td>{reading.event_id}</td>
              <td>{reading.source_id}</td>
              <td>{new Date(reading.timestamp).toLocaleString()}</td>
              {measurementNames.map((name) => {
                const raw = reading.measurements?.[name];
                const processed = reading.processed_measurements?.[name] ?? raw;
                return (
                  <td key={`m-${name}`}>
                    {raw == null ? "Missing" : String(raw)}
                    {" → "}
                    {processed == null ? "Missing" : String(processed)}
                  </td>
                );
              })}
              {attributeNames.map((name) => (
                <td key={`a-${name}`}>
                  {reading.attributes?.[name] == null
                    ? "Missing"
                    : String(reading.attributes[name])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function QualityTrendChart({ events }) {
  const rows = events.map((entry, index) => ({
    event: index + 1,
    raw: entry.quality?.raw_score ?? entry.quality?.raw?.score ?? null,
    processed: entry.quality?.processed_score
      ?? entry.quality?.processed?.score
      ?? null,
  }));
  if (!rows.some((row) => row.raw != null || row.processed != null)) return null;

  return (
    <div className="stream-chart">
      <h4>Raw versus processed quality (recent events)</h4>
      <ResponsiveContainer width="100%" height={200}>
        <LineChart data={rows}>
          <CartesianGrid strokeDasharray="3 3" stroke="#30363d" />
          <XAxis dataKey="event" />
          <YAxis domain={[0, 100]} />
          <Tooltip />
          <Line dataKey="raw" stroke="#f0883e" isAnimationActive={false} />
          <Line dataKey="processed" stroke="#3fb950" isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

function PersistentDatasetTables({ dataset }) {
  if (!dataset) return <p>Loading persistent dataset…</p>;
  if (!dataset.total_records) return <p>No unique observations have been stored yet.</p>;

  const renderTable = (title, rows) => {
    const columns = [...new Set(rows.flatMap((row) => Object.keys(row)))];
    return (
      <div className="integration-preview">
        <h4>{title}</h4>
        <p className="stream-description">
          Showing {rows.length} of {dataset.total_records} time-ordered observations.
        </p>
        <div className="stream-table-wrap">
          <table className="stream-table">
            <thead>
              <tr>{columns.map((column) => <th key={column}>{column}</th>)}</tr>
            </thead>
            <tbody>
              {rows.map((row, index) => (
                <tr key={`${row.event_id ?? index}-${index}`}>
                  {columns.map((column) => (
                    <td key={column}>
                      {row[column] == null
                        ? "Missing"
                        : typeof row[column] === "object"
                          ? JSON.stringify(row[column])
                          : String(row[column])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    );
  };

  return (
    <section className="card section">
      <h4 className="card__title">Persistent tabular observations</h4>
      {dataset.truncated && (
        <p className="stream-description">
          Dataset preview is limited to the most recent 100,000 records.
        </p>
      )}
      {dataset.time_series?.frequency_seconds && (
        <>
          <p className="stream-description">
            Expected interval: {dataset.time_series.frequency_seconds}s;
            {" "}{dataset.time_series.missing_interval_count ?? 0} missing interval(s).
            Interpolation is configured as past-only forward fill.
          </p>
          {dataset.resampled_records?.length > 0
            && renderTable("Resampled processed data", dataset.resampled_records.slice(-100))}
        </>
      )}
      <div className="stream-dataset-grid">
        {renderTable("Raw mapped records", dataset.raw_records ?? [])}
        {renderTable("Processed records", dataset.processed_records ?? [])}
      </div>
    </section>
  );
}

function GenericMeasurementsChart({ readings }) {
  const measurementNames = [...new Set(
    readings.flatMap((reading) => Object.keys(reading.processed_measurements ?? reading.measurements ?? {}))
  )].filter((name) =>
    readings.some((reading) => {
      const value = reading.processed_measurements?.[name] ?? reading.measurements?.[name];
      return typeof value === "number" && Number.isFinite(value);
    })
  );
  if (!measurementNames.length) return null;

  const data = readings.map((reading, index) => {
    const point = { arrival: index + 1 };
    measurementNames.forEach((name) => {
      point[name] = reading.processed_measurements?.[name] ?? reading.measurements?.[name] ?? null;
    });
    return point;
  });
  const colors = ["#58a6ff", "#3fb950", "#d2a8ff", "#f0883e", "#f778ba"];

  return (
    <div className="stream-chart">
      <h4>Processed numerical measurements</h4>
      <ResponsiveContainer width="100%" height={240}>
        <LineChart data={data}>
          <CartesianGrid strokeDasharray="3 3" stroke="#30363d" />
          <XAxis dataKey="arrival" />
          <YAxis />
          <Tooltip />
          {measurementNames.map((name, index) => (
            <Line
              key={name}
              type="linear"
              dataKey={name}
              stroke={colors[index % colors.length]}
              connectNulls={false}
              isAnimationActive={false}
            />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}

export default LiveStreamPage;