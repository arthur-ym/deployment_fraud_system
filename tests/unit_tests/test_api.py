import json
import math

import pytest
from fastapi.testclient import TestClient

from src.features import FEATURE_ORDER
from src.inference import FEATURE_AVERAGES, app, impute_nulls


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as client:
        yield client


def _complete_payload(payloads: list[dict]) -> dict:
    """A sample row whose non-imputable features are all present and non-null."""
    for row in payloads:
        if all(
            name in FEATURE_AVERAGES or row.get(name) is not None
            for name in FEATURE_ORDER
        ):
            return dict(row)
    raise AssertionError("no payload with only the three imputable features nullable")


def _request_logs(stdout: str) -> list[dict]:
    logs = []
    for line in stdout.splitlines():
        if not line.startswith("{"):
            continue
        record = json.loads(line)
        if record.get("event") == "request":
            logs.append(record)
    return logs


def test_prediction_is_probability(client, payloads):
    response = client.post(
        "/predict",
        json={"X": _complete_payload(payloads)},
    )

    assert response.status_code == 200, response.text
    assert set(response.json()) == {"prediction"}
    assert response.headers["X-Request-ID"]

    prediction = response.json()["prediction"]

    assert isinstance(prediction, (int, float))
    assert math.isfinite(prediction)
    assert 0 <= prediction <= 1


def test_missing_feature_is_logged(client, payloads, capsys):
    features = _complete_payload(payloads)
    features.pop("amount_cents")

    response = client.post("/predict", json={"X": features})

    assert response.status_code == 400, response.text
    logs = _request_logs(capsys.readouterr().out)
    assert len(logs) == 1
    assert logs[0]["request_id"] == response.headers["X-Request-ID"]
    assert logs[0]["http_status"] == 400
    assert logs[0]["error_category"] == "invalid_features"
    assert logs[0]["path"] == "/predict"
    assert "amount_cents" in logs[0]["error_message"]


def test_health_check_is_not_a_request_metric(client, capsys):
    response = client.get("/")

    assert response.status_code == 200
    assert _request_logs(capsys.readouterr().out) == []


def test_prediction_is_stored(client, payloads, monkeypatch):
    stored: dict = {}

    class FakeS3:
        def put_object(self, **kwargs):
            stored["kwargs"] = kwargs

    monkeypatch.setenv("PREDICTIONS_BUCKET", "predictions-test")
    monkeypatch.setenv("MODEL_VERSION", "test-model")
    monkeypatch.setattr("src.telemetry._s3_client", FakeS3())

    features = _complete_payload(payloads)
    response = client.post("/predict", json={"X": features})

    assert response.status_code == 200, response.text
    put = stored["kwargs"]
    body = json.loads(put["Body"])
    request_id = response.headers["X-Request-ID"]
    assert put["Bucket"] == "predictions-test"
    assert put["ContentType"] == "application/json"
    assert put["Key"] == f"predictions/dt={body['timestamp'][:10]}/{request_id}.json"
    assert body["request_id"] == request_id
    assert body["status"] == "success"
    assert body["http_status"] == 200
    assert body["fraud_probability"] == response.json()["prediction"]
    assert body["model_version"] == "test-model"
    assert body["error_category"] == "none"
    assert body["error_message"] is None
    assert body["features"]["amount_cents"] == features["amount_cents"]


def test_storage_is_skipped_without_a_bucket(client, payloads, monkeypatch):
    called = {"n": 0}

    class FakeS3:
        def put_object(self, **kwargs):
            called["n"] += 1

    monkeypatch.delenv("PREDICTIONS_BUCKET", raising=False)
    monkeypatch.setattr("src.telemetry._s3_client", FakeS3())

    response = client.post("/predict", json={"X": _complete_payload(payloads)})

    assert response.status_code == 200, response.text
    assert called["n"] == 0


def test_storage_failure_does_not_fail_the_request(
    client, payloads, monkeypatch, capsys
):
    class FakeS3:
        def put_object(self, **kwargs):
            raise RuntimeError("s3 down")

    monkeypatch.setenv("PREDICTIONS_BUCKET", "predictions-test")
    monkeypatch.setattr("src.telemetry._s3_client", FakeS3())

    response = client.post("/predict", json={"X": _complete_payload(payloads)})

    assert response.status_code == 200, response.text
    stdout = capsys.readouterr().out
    storage_errors = [
        json.loads(line)
        for line in stdout.splitlines()
        if line.startswith("{") and json.loads(line).get("event") == "storage_error"
    ]
    assert len(storage_errors) == 1
    assert storage_errors[0]["request_id"] == response.headers["X-Request-ID"]
    assert "s3 down" in storage_errors[0]["error_message"]


def test_impute_nulls_fills_three_features_without_mutating_input():
    source = {
        "V217": None,
        "V258": 2.0,
        "V265": None,
        "amount_cents": 10,
    }

    filled = impute_nulls(source)

    assert source == {
        "V217": None,
        "V258": 2.0,
        "V265": None,
        "amount_cents": 10,
    }
    assert filled is not source
    assert filled["V217"] == FEATURE_AVERAGES["V217"]
    assert filled["V258"] == 2.0
    assert filled["V265"] == FEATURE_AVERAGES["V265"]
    assert filled["amount_cents"] == 10
    assert "C2" not in filled

    other_null = {"V217": None, "amount_cents": None}
    filled_other = impute_nulls(other_null)
    assert filled_other["V217"] == FEATURE_AVERAGES["V217"]
    assert filled_other["amount_cents"] is None


def test_null_imputable_features_are_scored(client, payloads):
    features = _complete_payload(payloads)
    for name in FEATURE_AVERAGES:
        features[name] = None

    response = client.post("/predict", json={"X": features})

    assert response.status_code == 200, response.text
    prediction = response.json()["prediction"]
    assert isinstance(prediction, (int, float))
    assert math.isfinite(prediction)
    assert 0 <= prediction <= 1


def test_feature_averages_match_payload(payloads):
    assert set(FEATURE_AVERAGES) == {"V217", "V258", "V265"}
    for name, expected in FEATURE_AVERAGES.items():
        values = [row[name] for row in payloads if row[name] is not None]
        assert values
        assert sum(values) / len(values) == pytest.approx(expected, abs=1e-3)


def test_nulls_score_the_same_as_the_averages(client, payloads):
    nulled = _complete_payload(payloads)
    explicit = dict(nulled)
    for name in FEATURE_AVERAGES:
        nulled[name] = None
        explicit[name] = FEATURE_AVERAGES[name]

    null_response = client.post("/predict", json={"X": nulled})
    average_response = client.post("/predict", json={"X": explicit})

    assert null_response.status_code == 200, null_response.text
    assert average_response.status_code == 200, average_response.text
    assert null_response.json()["prediction"] == pytest.approx(
        average_response.json()["prediction"]
    )


def test_non_numeric_feature_is_rejected(client, payloads, capsys):
    features = _complete_payload(payloads)
    features["amount_cents"] = "abc"

    response = client.post("/predict", json={"X": features})

    assert response.status_code == 400, response.text
    logs = _request_logs(capsys.readouterr().out)
    assert len(logs) == 1
    assert logs[0]["request_id"] == response.headers["X-Request-ID"]
    assert logs[0]["http_status"] == 400
    assert logs[0]["error_category"] == "invalid_features"
    assert logs[0]["error_message"].startswith(
        "Failed to convert features to numeric array"
    )


def test_malformed_body_is_logged_as_client_error(client, capsys):
    response = client.post("/predict", json={})

    assert response.status_code == 422, response.text
    logs = _request_logs(capsys.readouterr().out)
    assert len(logs) == 1
    assert logs[0]["request_id"] == response.headers["X-Request-ID"]
    assert logs[0]["http_status"] == 422
    assert logs[0]["error_category"] == "client_error"
    assert logs[0]["error_message"] == "Request validation failed"
    assert logs[0]["path"] == "/predict"


def test_predict_without_a_loaded_model(client, payloads, monkeypatch, capsys):
    monkeypatch.setattr("src.inference.model", None)

    response = client.post("/predict", json={"X": _complete_payload(payloads)})

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "Model not loaded"
    logs = _request_logs(capsys.readouterr().out)
    assert len(logs) == 1
    assert logs[0]["request_id"] == response.headers["X-Request-ID"]
    assert logs[0]["http_status"] == 500
    assert logs[0]["error_category"] == "server_error"
    assert logs[0]["error_message"] == "Model not loaded"


def test_model_exception_is_logged_as_model_error(
    client, payloads, monkeypatch, capsys
):
    def _raise(_features):
        raise RuntimeError("boom")

    monkeypatch.setattr("src.inference.model.predict_proba", _raise)

    response = client.post("/predict", json={"X": _complete_payload(payloads)})

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "boom"
    logs = _request_logs(capsys.readouterr().out)
    assert len(logs) == 1
    assert logs[0]["request_id"] == response.headers["X-Request-ID"]
    assert logs[0]["http_status"] == 500
    assert logs[0]["error_category"] == "model_error"
    assert "boom" in logs[0]["error_message"]


def test_stored_features_keep_the_nulls_the_client_sent(client, payloads, monkeypatch):
    stored: dict = {}

    class FakeS3:
        def put_object(self, **kwargs):
            stored["kwargs"] = kwargs

    monkeypatch.setenv("PREDICTIONS_BUCKET", "predictions-test")
    monkeypatch.setattr("src.telemetry._s3_client", FakeS3())

    features = _complete_payload(payloads)
    for name in FEATURE_AVERAGES:
        features[name] = None

    response = client.post("/predict", json={"X": features})

    assert response.status_code == 200, response.text
    body = json.loads(stored["kwargs"]["Body"])
    assert body["fraud_probability"] == response.json()["prediction"]
    for name in FEATURE_AVERAGES:
        assert body["features"][name] is None
