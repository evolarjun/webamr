# Testing

This project has two levels of tests: **unit tests** (no external dependencies) and **integration tests** (require GCP credentials).

## Prerequisites

Activate the virtual environment before running any tests:

```bash
cd /path/to/webamr
source .venv/bin/activate
pip install pytest flask werkzeug  # if not already installed
```

---

## Unit Tests

Unit tests mock all GCP services (Firestore, Cloud Storage, Pub/Sub) and the `amrfinder` binary. No real credentials or Docker image are required.

### Run all unit tests

```bash
pytest tests/test_worker.py tests/test_frontend.py -v
```

### Test files

| File | What it tests |
|---|---|
| `tests/test_worker.py` | Worker Flask endpoint (`/`), GCS `download_blob`/`upload_blob` helpers, `run_amrfinder` command construction |
| `tests/test_frontend.py` | Frontend Flask routes: `GET /`, `POST /analyze`, `GET /get-results/<id>`, `GET /output/<id>`, `GET /stderr/<id>` |

### Run a single test file

```bash
pytest tests/test_worker.py -v
pytest tests/test_frontend.py -v
```

### Run a specific test class or test

```bash
pytest tests/test_worker.py::TestRunAmrfinder -v
pytest tests/test_frontend.py::TestAnalyze::test_pubsub_publish_called -v
```

---

## Integration Tests

Integration tests wire the **frontend and worker Flask apps together** in a single pytest process. Pub/Sub is intercepted (not real), but **GCS and Firestore are real** -- tests create temporary files/documents and clean them up afterward.

`amrfinder` is **not required locally** -- it is mocked with fake TSV output so these tests work on any machine with valid GCP credentials.

### Prerequisites

1. Valid GCP credentials:
   ```bash
   gcloud auth application-default login
   ```

2. Set environment variables:
   ```bash
   source set_variables.sh
   ```

### Run the integration tests

```bash
source set_variables.sh
pytest tests/test_integration.py -v
```

### What is tested

| Test | Description |
|---|---|
| `test_submit_and_process_job` | Full flow: upload file via frontend -> intercept Pub/Sub message -> forward to worker -> verify results retrievable from frontend |
| `test_submit_with_organism` | Same flow with an organism parameter, verifies it flows through to the worker payload |
| `test_failed_job_reports_error` | Worker fails -> verify frontend reports the error via Firestore |
| `test_download_output_file` | After processing, verify the TSV output is downloadable via `GET /output/<id>` |

---

## Interactive Local Full Stack Testing (Level 4)

To run and verify the full application locally in your browser before deploying:

```bash
./run_local.sh
```

Once you see:
```
============================================================
  WebAMR is ready for testing!
  Open your browser and navigate to: http://localhost:5000
  Press Ctrl+C to stop both frontend and worker.
============================================================
```

Go to the URL and try running something. Runs with production services for Cloud Storage and Firestore, but not Pub/Sub.

This unified runner:
1. Starts Colima if not already running (`colima start --vm-type vz --mount-type virtiofs --cpu 4 --memory 8`).
2. Builds the local worker Docker container (`amr-worker-local`).
3. Starts the worker container on port 8081 with GCP credentials mounted for Firestore and GCS.
4. Starts the local Flask frontend on port 5000 with `WORKER_URL=http://localhost:8081` so job submissions dispatch directly to the local worker rather than publishing to the GCP Pub/Sub topic.
5. Prompts you with the local browser URL (`http://localhost:5000`).
6. Cleans up the Docker container and frontend when you press Ctrl+C or close the terminal.

To stop all local services at any time from another terminal:
```bash
./stop_local.sh
```

---

## Manual Testing with Docker (Colima)

If you are on macOS and want to test the worker Docker image locally using [Colima](https://github.com/abiosoft/colima), follow these steps:

### 1. Start Colima
Run the following command to start the Docker engine with optimized virtualization and resource allocation:

```bash
colima start --vm-type vz --mount-type virtiofs --cpu 4 --memory 8
```

### 2. Build and Run the Worker

#### Option A: Using `worker/test_worker_local.sh` (Recommended)

The `worker/test_worker_local.sh` script automates copying `VERSION.txt`, building the `amr-worker-local` image, and running the container on port `8080` with your GCP Application Default Credentials and environment variables:

```bash
# 1. Authenticate and load environment variables from the repo root
gcloud auth application-default login
source set_variables.sh

# 2. Build and start the worker container
cd worker/
./test_worker_local.sh
```

What the script does:
- Verifies that `PROJECT_ID`, `BUCKET_NAME`, and `OUTPUT_BUCKET` are set.
- Copies `../VERSION.txt` into `worker/` and builds the `amr-worker-local` Docker image.
- Starts `amr-worker-local` (`--rm -it`) on `http://localhost:8080`, mounting `$HOME/.config/gcloud/application_default_credentials.json` read-only at `/tmp/keys/adc.json`.
- Press `Ctrl+C` to stop and remove the container.

Once running, you can test it from another terminal:
- Send a mock Pub/Sub job payload using `worker/send_test_job.sh` (after running `source set_variables.sh`):
  ```bash
  cd worker/
  ./send_test_job.sh [JOB_ID] [JOB_NAME]
  ```
- Or open a shell inside the running container to inspect installed tools (such as `amrrules`):
  ```bash
  docker exec -it amr-worker-local bash
  amrrules --list-organisms
  ```

#### Option B: Manual Docker commands

Once Colima is running, you can also build and run the container manually:

```bash
# Build the worker image
docker build -t amrfinder-worker ./worker

# Run the container locally with GCP credentials
docker run -p 8080:8080 \
  -e GOOGLE_APPLICATION_CREDENTIALS=/tmp/keys/google_creds.json \
  -v ~/.config/gcloud/application_default_credentials.json:/tmp/keys/google_creds.json \
  -e PROJECT_ID=$(gcloud config get-value project) \
  amrfinder-worker
```

> **Note**: Sharing your host's credentials allows the local container to interact with real GCP services (like Firestore and GCS) using your personal identity.

The worker will be available at `http://localhost:8080`.

### 3. Verification

To ensure the Docker image is fully functional, run the following verification steps:

#### Verify Binaries
Check that AMRFinderPlus and its dependencies are correctly installed:
```bash
docker run --rm amrfinder-worker amrfinder --version
```

#### Run Unit Tests Inside Container
Verify the Python environment and dependencies by running unit tests inside the container (this mounts your local `tests` directory):
```bash
docker run --rm -v $(pwd)/tests:/app/tests amrfinder-worker /bin/bash -c "pip install pytest && pytest tests/test_worker.py"
```

#### API Smoke Test
Start the container and send a mock Pub/Sub message to verify the Flask application logic:
```bash
# Start the container in the background
docker run -d -p 8080:8080 --name amr-test amrfinder-worker

# Send a dummy Pub/Sub push message
curl -X POST http://localhost:8080/ \
  -H "Content-Type: application/json" \
  -d '{"message": {"data": "eyJqb2JfaWQiOiAidGVzdCIsICJnY3NfdXJpIjogImdzOi8vYnVja2V0L2ZpbGUuZmFzdGEifQ=="}}'

# Check the container logs for successful decoding and processing steps
docker logs amr-test

# Clean up
docker stop amr-test && docker rm amr-test
```

---
### Debugging

To run the Flask frontend locally in debug mode (enables debug logs and auto-reload), set the `FLASK_DEBUG` environment variable:
```bash
export FLASK_DEBUG=1
python -m flask --app frontend/main run -p 8080
```

---

## Run Everything

```bash
# Unit tests (no Docker or GCP credentials needed)
pytest tests/test_worker.py tests/test_frontend.py -v

# Integration tests (requires GCP credentials + source set_variables.sh)
source set_variables.sh
pytest tests/test_integration.py -v

# All tests at once
source set_variables.sh
pytest tests/ -v
```

---

## Production E2E Tests

These tests make real HTTPS requests to the **deployed** Cloud Run frontend service,
running the full pipeline end-to-end with actual AMRFinderPlus compute.

> **Note**: These tests consume real GCP resources (Cloud Run, GCS, Firestore, Pub/Sub)
> and may take up to 10 minutes per run. They clean up after themselves.

### Prerequisites

1. Valid GCP credentials and environment variables:
   ```bash
   gcloud auth application-default login
   source set_variables.sh
   ```

2. Export the deployed frontend URL:
   ```bash
   export FRONTEND_URL=$(gcloud run services describe amr-frontend \
     --region $REGION --format='value(status.url)')
   ```

### Run the production E2E tests

```bash
source set_variables.sh
export FRONTEND_URL=$(gcloud run services describe amr-frontend --region $REGION --format='value(status.url)')
pytest tests/test_e2e_production.py -v -s
```

### What is tested

| Test | Description |
|---|---|
| `test_full_job_lifecycle` | Submits a real FASTA file, polls until complete, verifies the HTML results table and TSV download |
| `test_results_page_is_accessible` | Submits a job and immediately verifies the `/results/<id>` shareable page loads |
| `test_unknown_job_id_returns_404` | Verifies that an unknown job ID returns a 404 response (quick, no GCP compute) |

