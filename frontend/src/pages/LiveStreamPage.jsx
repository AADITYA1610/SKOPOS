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
import { Link, useLocation } from "react-router-dom";
import { useAuth } from "../context/AuthContext";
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
  const location = useLocation();
  const [integrations, setIntegrations] = useState([]);
  const [active, setActive] = useState(null);
  const [streamSession, setStreamSession] = useState(null);
  const [formError, setFormError] = useState("");
  const [notice, setNotice] = useState("");
  const [testResult, setTestResult] = useState(null);
  const [editingId, setEditingId] = useState(null);
  const [form, setForm] = useState({
    name: "",
    url: "",
    interval_seconds: "30",
    collection_path: "",
    auth_mode: "none",
    credential: "",
    header_name: "X-API-Key",
    event_id_path: "id",
    timestamp_path: "timestamp",
    source_id_path: "",
    measurement_paths: '{"value":"value"}',
    attribute_paths: "{}",
  });

  const loadIntegrations = useCallback(async () => {
    if (!isAuthenticated) return;
    try {
      const { data } = await api.get("/integrations");
      setIntegrations(data);
      setActive((current) => {
        if (!current) return null;
        const latest = data.find(
          (item) => item.integration_id === current.integration_id
        );
        return latest?.enabled ? latest : null;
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

  function updateField(event) {
    const { name, value } = event.target;
    setForm((current) => ({ ...current, [name]: value }));
  }

  function buildConfig() {
    let measurementPaths;
    let attributePaths;
    try {
      measurementPaths = JSON.parse(form.measurement_paths);
      attributePaths = JSON.parse(form.attribute_paths);
    } catch {
      throw new Error("Measurement and attribute mappings must be valid JSON objects.");
    }
    if (
      !measurementPaths ||
      typeof measurementPaths !== "object" ||
      Array.isArray(measurementPaths) ||
      !attributePaths ||
      typeof attributePaths !== "object" ||
      Array.isArray(attributePaths)
    ) {
      throw new Error("Measurement and attribute mappings must be JSON objects.");
    }

    return {
      name: form.name,
      url: form.url,
      interval_seconds: Number(form.interval_seconds),
      collection_path: form.collection_path,
      auth: {
        mode: form.auth_mode,
        credential: form.auth_mode === "none" ? null : form.credential,
        header_name: form.header_name,
      },
      mapping: {
        event_id_path: form.event_id_path,
        timestamp_path: form.timestamp_path,
        source_id_path: form.source_id_path || null,
        measurement_paths: measurementPaths,
        attribute_paths: attributePaths,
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
      setNotice(`Connection succeeded: ${data.event_count} event(s) mapped.`);
    } catch (requestError) {
      setFormError(
        requestError.message === "Measurement and attribute mappings must be valid JSON objects."
          || requestError.message === "Measurement and attribute mappings must be JSON objects."
          ? requestError.message
          : getErrorMessage(requestError)
      );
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
      setFormError(
        requestError.message.startsWith("Measurement and attribute mappings")
          ? requestError.message
          : getErrorMessage(requestError)
      );
    }
  }

  function editIntegration(integration) {
    setEditingId(integration.integration_id);
    setForm({
      name: integration.name,
      url: integration.url,
      interval_seconds: String(integration.interval_seconds),
      collection_path: integration.collection_path,
      auth_mode: integration.auth.mode,
      credential: "",
      header_name: integration.auth.header_name,
      event_id_path: integration.mapping.event_id_path,
      timestamp_path: integration.mapping.timestamp_path,
      source_id_path: integration.mapping.source_id_path || "",
      measurement_paths: JSON.stringify(integration.mapping.measurement_paths, null, 2),
      attribute_paths: JSON.stringify(integration.mapping.attribute_paths, null, 2),
    });
    setFormError("");
    setNotice(
      integration.auth.credential_configured
        ? "Enter the credential again before saving this integration."
        : ""
    );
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
            Authentication
            <select name="auth_mode" value={form.auth_mode} onChange={updateField}>
              <option value="none">None</option>
              <option value="bearer">Bearer token</option>
              <option value="api_key">API key header</option>
            </select>
          </label>
          {form.auth_mode === "api_key" && (
            <label>
              API key header
              <input name="header_name" value={form.header_name} onChange={updateField} />
            </label>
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
          <label>
            Event ID path
            <input name="event_id_path" value={form.event_id_path} onChange={updateField} required />
          </label>
          <label>
            Timestamp path
            <input name="timestamp_path" value={form.timestamp_path} onChange={updateField} required />
          </label>
          <label>
            Source ID path (optional)
            <input name="source_id_path" value={form.source_id_path} onChange={updateField} />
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
          <strong>Mapped sample events</strong>
          <pre>{JSON.stringify(testResult.sample_events, null, 2)}</pre>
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
            </div>
            <div className="integration-item__actions">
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
            <Metric label="Total received" value={streamSession.total_received} />
            <Metric label="Recent window" value={streamSession.window_count} />
            <Metric
              label="Completeness"
              value={
                streamSession.quality_summary?.completeness_percentage == null
                  ? "—"
                  : `${streamSession.quality_summary.completeness_percentage}%`
              }
            />
          </div>
          <GenericEventTable readings={streamSession.readings ?? []} />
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
            {measurementNames.map((name) => <th key={`m-${name}`}>{name}</th>)}
            {attributeNames.map((name) => <th key={`a-${name}`}>{name}</th>)}
          </tr>
        </thead>
        <tbody>
          {[...readings].reverse().map((reading, index) => (
            <tr key={`${reading.received_at}-${index}`}>
              <td>{reading.event_id}</td>
              <td>{reading.source_id}</td>
              <td>{new Date(reading.timestamp).toLocaleString()}</td>
              {measurementNames.map((name) => (
                <td key={`m-${name}`}>{reading.measurements?.[name] ?? "Missing"}</td>
              ))}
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

export default LiveStreamPage;