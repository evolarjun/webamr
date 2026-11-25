#!/bin/bash
# send_test_job.sh - Send test payload to locally running worker container
set -e

if [ -z "${PROJECT_ID}" ] || [ -z "${BUCKET_NAME}" ] || [ -z "${OUTPUT_BUCKET}" ]; then
  echo "Error: PROJECT_ID, BUCKET_NAME, and OUTPUT_BUCKET must be set."
  echo "Run: source set_variables.sh  before running this script."
  exit 1
fi

JOB_ID="${1:-f21a07cd-a330-4cb9-8eb6-55bcd8cd5e4c}"
JOB_NAME="${2:-}"
GCS_URI="gs://${BUCKET_NAME}/${JOB_ID}/GCA_032280225.1_PDT001702457.1_genomic.fna.gz"

if [ -n "${JOB_NAME}" ]; then
  PAYLOAD='{"job_id":"'${JOB_ID}'","job_name":"'${JOB_NAME}'","gcs_uri":"'${GCS_URI}'","nuc_filename":"GCA_032280225.1_PDT001702457.1_genomic.fna.gz","prot_filename":"GCA_032280225.1_PDT001702457.1_protein.faa.gz","gff_filename":"GCA_032280225.1_PDT001702457.1_genomic.gff.gz","parameters":{"print_node":true,"has_nucleotide":true,"plus_flag":true,"has_protein":true,"annotation_format":"standard","organism":"Escherichia","amrrules_organism":"s__Escherichia coli"}}'
else
  PAYLOAD='{"job_id":"'${JOB_ID}'","gcs_uri":"'${GCS_URI}'","nuc_filename":"GCA_032280225.1_PDT001702457.1_genomic.fna.gz","prot_filename":"GCA_032280225.1_PDT001702457.1_protein.faa.gz","gff_filename":"GCA_032280225.1_PDT001702457.1_genomic.gff.gz","parameters":{"print_node":true,"has_nucleotide":true,"plus_flag":true,"has_protein":true,"annotation_format":"standard","organism":"Escherichia","amrrules_organism":"s__Escherichia coli"}}'
fi

B64_DATA=$(echo -n "${PAYLOAD}" | base64 | tr -d '\n')

echo "Sending test job payload for job_id '${JOB_ID}' to http://localhost:8080/..."

curl -X POST http://localhost:8080/ \
  -H "Content-Type: application/json" \
  -d '{"message":{"data":"'${B64_DATA}'"}}'

echo ""
