#!/bin/bash
# test_worker_local.sh - Build and run the worker Docker image locally
#
# Usage:
#   cd worker/
#   ./test_worker_local.sh          # Build and start the container
#
# Then in another terminal, send a test payload:
#   source ../set_variables.sh
#   curl -X POST http://localhost:8080/ \
#     -H "Content-Type: application/json" \
#     -d '{
#       "message": {
#         "data": "'$(echo -n '{"job_id":"test-local-001","gcs_uri":"gs://amr-input-bucket-amrfinder/YOUR_JOB_ID/file.fna.gz","parameters":{"has_nucleotide":true,"organism":"Escherichia","plus_flag":true,"print_node":true,"annotation_format":"standard","amrrules_organism":"s__Escherichia coli"}}' | base64)'"
#       }
#     }'
#
# To test just the amrrules CLI inside the container:
#   docker exec -it amr-worker-local bash
#   amrrules --list-organisms
#   amrrules --help

set -e

if [ -z "${PROJECT_ID}" ] || [ -z "${BUCKET_NAME}" ] || [ -z "${OUTPUT_BUCKET}" ]; then
  echo "Error: PROJECT_ID, BUCKET_NAME, and OUTPUT_BUCKET must be set."
  echo "Run: source set_variables.sh  before running this script."
  exit 1
fi

IMAGE_NAME="amr-worker-local"
CONTAINER_NAME="amr-worker-local"

echo "---------------------------------------------------------"
echo "Building worker image locally..."
echo "---------------------------------------------------------"

cp ../VERSION.txt .

docker build -t $IMAGE_NAME .

echo "---------------------------------------------------------"
echo "Starting worker container on port 8080..."
echo "Press Ctrl+C to stop."
echo "---------------------------------------------------------"

# Pass through GCP credentials for local Firestore/GCS access.
# Requires: gcloud auth application-default login
docker run --rm -it \
  --name $CONTAINER_NAME \
  -p 8080:8080 \
  -e GOOGLE_APPLICATION_CREDENTIALS=/tmp/keys/adc.json \
  -e PROJECT_ID="${PROJECT_ID}" \
  -e OUTPUT_BUCKET="${OUTPUT_BUCKET}" \
  -v "$HOME/.config/gcloud/application_default_credentials.json":/tmp/keys/adc.json:ro \
  $IMAGE_NAME
