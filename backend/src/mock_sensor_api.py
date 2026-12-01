"""Deterministic ASGI sensor API fixture for connector and preprocessing tests."""

from fastapi import FastAPI, HTTPException


_BATCHES = [
    [
        {
            "id": "sensor-a-001",
            "timestamp": "2026-01-01T00:00:00Z",
            "sensor_id": "sensor-a",
            "temperature": 20.0,
            "humidity": 44.0,
        },
        {
            "id": "sensor-a-002",
            "timestamp": "2026-01-01T00:30:00Z",
            "sensor_id": "sensor-a",
            "temperature": None,
            "humidity": 45.0,
        },
        {
            "id": "sensor-a-002",
            "timestamp": "2026-01-01T00:30:00Z",
            "sensor_id": "sensor-a",
            "temperature": None,
            "humidity": 45.0,
        },
    ],
    [
        {
            "id": "sensor-a-002",
            "timestamp": "2026-01-01T00:30:00Z",
            "sensor_id": "sensor-a",
            "temperature": None,
            "humidity": 45.0,
        },
        {
            "id": "sensor-a-003",
            "timestamp": "2026-01-01T01:00:00Z",
            "sensor_id": "sensor-a",
            "temperature": 1000.0,
            "humidity": 47.0,
        },
        {
            "id": "sensor-a-004",
            "timestamp": "2026-01-01T01:30:00Z",
            "sensor_id": "sensor-a",
            "temperature": "sensor-offline",
            "humidity": 48.0,
        },
        {
            "id": "sensor-a-005",
            "timestamp": "2026-01-01T02:30:00Z",
            "sensor_id": "sensor-a",
            "temperature": 22.0,
            "humidity": 49.0,
            "battery_voltage": 3.6,
        },
    ],
    [
        {
            "id": f"sensor-a-{sequence:03d}",
            "timestamp": f"2026-01-01T{hour:02d}:{minute:02d}:00Z",
            "sensor_id": "sensor-a",
            "temperature": temperature,
            "humidity": 50 + sequence,
            "battery_voltage": 3.6,
        }
        for sequence, (hour, minute, temperature) in enumerate(
            [
                (3, 0, 22.0),
                (3, 30, 22.2),
                (4, 0, 22.1),
                (4, 30, 22.3),
                (5, 0, 22.4),
                (5, 30, 22.5),
                (6, 0, 41.0),
                (6, 30, 42.0),
                (7, 0, 43.0),
                (7, 30, 44.0),
            ],
            start=6,
        )
    ],
]

app = FastAPI(title="SCOPOS deterministic mock sensor API")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/sensors/batches/{sequence}")
def get_sensor_batch(sequence: int):
    if sequence < 0 or sequence >= len(_BATCHES):
        raise HTTPException(status_code=404, detail="Unknown deterministic batch")
    return {"items": _BATCHES[sequence]}
