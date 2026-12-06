# deployment_fraud_system
Deploy fraud system

## Predict

`POST /predict` takes `{"X": {"feature_name": value, ...}}` and returns `{"prediction": <probability>}`.

`V217`, `V258`, and `V265` may be JSON `null`. Those nulls are filled with `FEATURE_AVERAGES` in `src/inference.py` before the model runs. Each average is the mean of the non-null values for that feature in `artifacts/payload_test.json`. Every other feature must be present and non-null. A missing key, or a null on any other feature, is HTTP 400. The logged and stored feature object is the JSON the client sent.
