import base64
import io
import json
import logging
import os
import re
import shutil
import threading
import time
import traceback
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from flask import Flask, send_file, request, jsonify, render_template, send_from_directory, redirect
from markupsafe import escape
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from google.cloud import storage, pubsub_v1, firestore
from google.cloud.exceptions import NotFound
from werkzeug.utils import secure_filename
from werkzeug.datastructures import FileStorage

# set values to environment variables else listed here
UPLOAD_FOLDER_BASE = os.environ.get('UPLOAD_FOLDER_BASE', 'uploads')
# base bucket name for app
PROJECT_ID = os.environ.get('PROJECT_ID', 'amrfinder')
BUCKET_NAME = os.environ.get('BUCKET_NAME', f'amr-input-bucket-{PROJECT_ID}')
TOPIC_ID = os.environ.get('TOPIC_ID', 'amr-jobs-topic')
OUTPUT_BUCKET = os.environ.get('OUTPUT_BUCKET', f'amr-output-bucket-{PROJECT_ID}')

#app_dir = os.path.dirname(os.path.abspath(__file__))
#amrfinder_path = os.path.join(app_dir, 'bin', 'amrfinder')
amrfinder_path = 'amrfinder'

_storage_client = None
_firestore_client = None
_publisher = None

def get_storage_client():
    global _storage_client
    if _storage_client is None:
        _storage_client = storage.Client(project=PROJECT_ID)
    return _storage_client

def get_firestore_client():
    global _firestore_client
    if _firestore_client is None:
        _firestore_client = firestore.Client(project=PROJECT_ID)
    return _firestore_client

def get_publisher():
    global _publisher
    if _publisher is None:
        _publisher = pubsub_v1.PublisherClient()
    return _publisher

APP_VERSION = "unknown"
for version_candidate in [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'VERSION.txt'),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'VERSION.txt'),
    'VERSION.txt'
]:
    if os.path.exists(version_candidate):
        try:
            with open(version_candidate, 'r') as f:
                APP_VERSION = f.read().strip()
                break
        except Exception:
            pass

ORGANISM_MAPPING = {}
try:
    mapping_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'organism_mapping.json')
    if not os.path.exists(mapping_path):
        mapping_path = 'organism_mapping.json'
    with open(mapping_path, 'r') as f:
        ORGANISM_MAPPING = json.load(f)
except Exception as e:
    logging.error(f"Failed to load organism_mapping.json: {e}")

AMRRULES_SPECIES = sorted(list(set(ORGANISM_MAPPING.values()) | {
    "s__Acinetobacter baumannii",
    "s__Bordetella pertussis",
    "s__Burkholderia pseudomallei",
    "s__Campylobacter jejuni",
    "s__Enterobacter hormaechei",
    "s__Enterobacter roggenkampii",
    "s__Enterococcus faecalis",
    "s__Enterococcus faecium",
    "s__Escherichia coli",
    "s__Klebsiella oxytoca",
    "s__Klebsiella pneumoniae",
    "s__Neisseria gonorrhoeae",
    "s__Neisseria meningitidis",
    "s__Pseudomonas aeruginosa",
    "s__Salmonella enterica",
    "s__Staphylococcus aureus"
}))

app = Flask(__name__, static_folder='static')
app.config['UPLOAD_FOLDER_BASE'] = UPLOAD_FOLDER_BASE
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # 10 MB limit
logging.basicConfig(level=logging.INFO)

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],      # no global limit - only apply where decorated
    storage_uri="memory://",
)

@app.errorhandler(429)
def ratelimit_error(e):
    msg = "Rate limit exceeded. Please wait a minute before submitting another job."
    if _wants_html(request):
        return _render_index_page(error_message=msg, status_code=429)
    return jsonify(error=msg), 429

def generate_user_id():
    return str(uuid.uuid4())

def read_file(filename):
    """Reads the contents of a file.

    Args:
        filename: The name of the file to read.

    Returns:
        The contents of the file as a string.
    """
    file_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    if not os.path.exists(file_path):
        file_path = filename
    with open(file_path, 'r') as file:
        contents = file.read()
    return contents

def tabulize(tab_delimited):
    """Converts a tab-delimited string into an HTML table.

    Args: 
        tab_delimited: A string containing the tab-delimited data.

    Returns:
        A string containing the HTML table.
    """
    if not tab_delimited:
        return ""
    lines = tab_delimited.decode('utf-8').strip().split('\n')
    if not lines or not lines[0]:
        return ""
        
    headers = lines[0].split('\t')
    
    # Identify Hierarchy node, Closest reference accession, and HMM accession columns for special linking
    hierarchy_node_idx = -1
    closest_ref_idx = -1
    hmm_acc_idx = -1
    for i, h in enumerate(headers):
        h_lower = h.strip().lower()
        if h_lower == "hierarchy node":
            hierarchy_node_idx = i
        elif h_lower == "closest reference accession":
            closest_ref_idx = i
        elif h_lower == "hmm accession":
            hmm_acc_idx = i

    rows = [line.split('\t') for line in lines[1:]]
    html = '<div class="table-container"><table><thead><tr>'
    for header in headers:
        html += f'<th>{escape(header)}</th>\n'
    html += '</tr></thead><tbody>\n'
    for row in rows:
        html += '<tr>'
        for i, cell in enumerate(row):
            cell_stripped = cell.strip()
            cell_lower = cell_stripped.lower()
            # Only link if it's the Hierarchy node column and has a valid-looking value
            if i == hierarchy_node_idx and cell_stripped and cell_lower not in ("n/a", "na"):
                node_id = cell_stripped
                escaped_node_id = escape(node_id)
                content = f'<a href="https://www.ncbi.nlm.nih.gov/pathogens/genehierarchy/#node_id:{escaped_node_id}" target="_blank">{escaped_node_id}</a>'
            # Link HMM accession column to Reference Gene Hierarchy
            elif i == hmm_acc_idx and cell_stripped and cell_lower not in ("n/a", "na"):
                val = cell_stripped
                escaped_val = escape(val)
                content = f'<a href="https://www.ncbi.nlm.nih.gov/pathogens/genehierarchy/#{escaped_val}" target="_blank">{escaped_val}</a>'
            # Link Closest reference accession column to RefGene catalog
            elif i == closest_ref_idx and cell_stripped and cell_lower not in ("n/a", "na"):
                val = cell_stripped
                if ':' in val:
                    parts = val.split(':', 1)
                    accession = parts[0].strip()
                    suffix = ":" + parts[1]
                    escaped_accession = escape(accession)
                    escaped_suffix = escape(suffix)
                    content = f'<a href="https://www.ncbi.nlm.nih.gov/pathogens/refgene/#{escaped_accession}" target="_blank">{escaped_accession}</a>{escaped_suffix}'
                else:
                    escaped_accession = escape(val)
                    content = f'<a href="https://www.ncbi.nlm.nih.gov/pathogens/refgene/#{escaped_accession}" target="_blank">{escaped_accession}</a>'
            else:
                content = escape(cell)
            html += f'<td>{content}</td>'
        html += '</tr>\n'
    html += '</tbody></table></div>'
    return html
   
def organism_select(selected=None):
    """Reads the file taxgroup.tsv and returns select element text of the first column from this file

    Args:
        selected: The currently selected organism option value, if any.

    Returns:
        A string containing the HTML select element options.
    """
    taxgroup_file = read_file("taxgroup.tsv")
    lines = taxgroup_file.strip().split('\n')
    #print(lines)
    options = []
    for line in lines[1:]:
        val = line.split()[0]
        sel = ' selected' if selected and val == selected else ''
        options.append(f'<option value="{val}"{sel}>{val}</option>')
    return '\n'.join(options)

def _get_memory_usage_mb():
    """Returns current process max RSS memory usage in MB."""
    try:
        rusage = resource.getrusage(resource.RUSAGE_SELF)
        return rusage.ru_maxrss / 1024.0
    except Exception:
        return 0.0

def upload_to_gcs(bucket_name, source_file, destination_blob_name):
    """Uploads a file (filename or file-like object) to the bucket."""
    storage_client = get_storage_client()
    bucket = storage_client.bucket(bucket_name)
    blob = bucket.blob(destination_blob_name)
    if isinstance(source_file, str):
        blob.upload_from_filename(source_file)
    else:
        source_file.seek(0)
        blob.upload_from_file(source_file)

def dispatch_to_local_worker(worker_url, message_str):
    """Sends a Pub/Sub-like push envelope directly to a local worker."""
    try:
        b64_data = base64.b64encode(message_str.encode("utf-8")).decode("utf-8")
        envelope = {
            "message": {
                "data": b64_data,
                "messageId": f"local-{int(time.time())}"
            }
        }
        target_url = worker_url.rstrip("/") + "/"
        req = urllib.request.Request(
            target_url,
            data=json.dumps(envelope).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=300) as response:
            print(f"Dispatched job to local worker at {target_url}: status {response.status}")
    except Exception as e:
        print(f"Error dispatching to local worker ({worker_url}): {e}")


def send_pubsub_message(message):
    """Sends a message to the Pub/Sub topic, or directly to a local worker if WORKER_URL is set."""
    worker_url = os.environ.get("WORKER_URL")
    if worker_url:
        thread = threading.Thread(
            target=dispatch_to_local_worker,
            args=(worker_url, message),
            daemon=True
        )
        thread.start()
        return

    publisher = get_publisher()
    topic_path = publisher.topic_path(PROJECT_ID, TOPIC_ID)

    data = message.encode("utf-8")
    future = publisher.publish(topic_path, data)
    try:
        print(f"Published message ID: {future.result()}")
    except Exception as e:
        print(f"Error publishing message: {e}")

# Cache the database version to avoid fetching it on every page load
VERSION_CACHE_TTL_SECONDS = 15 * 60
cached_db_version = None
cached_software_version = None
cached_amrrules_version = None
cached_versions_updated_at = None

@app.context_processor
def inject_version():
    return dict(frontend_version=APP_VERSION)

@app.route('/version')
def version_info():
    return jsonify({"frontend_version": APP_VERSION})

def _get_versions():
    """Retrieve or cache AMRFinderPlus DB, software, and AMRrules versions from GCS."""
    global cached_db_version, cached_software_version, cached_amrrules_version, cached_versions_updated_at
    now = time.monotonic()
    cache_valid = (
        cached_versions_updated_at is not None
        and (now - cached_versions_updated_at) < VERSION_CACHE_TTL_SECONDS
        and cached_db_version
        and cached_software_version
        and cached_amrrules_version
    )
    if not cache_valid:
        try:
            storage_client = get_storage_client()
            bucket = storage_client.bucket(OUTPUT_BUCKET)
            try:
                db_v = bucket.blob("config/database_version.txt").download_as_string().decode('utf-8').strip()
                soft_v = bucket.blob("config/software_version.txt").download_as_string().decode('utf-8').strip()
                try:
                    amrrules_v = bucket.blob("config/amrrules_version.txt").download_as_string().decode('utf-8').strip()
                except NotFound:
                    amrrules_v = "Run job to refresh"
                cached_db_version = db_v
                cached_software_version = soft_v
                cached_amrrules_version = amrrules_v
                cached_versions_updated_at = now
            except NotFound:
                return "Run job to refresh", "Run job to refresh", "Run job to refresh"
        except Exception as e:
            print(f"Error fetching versions: {e}")
            if cached_db_version and cached_software_version and cached_amrrules_version:
                return (
                    cached_db_version,
                    cached_software_version,
                    cached_amrrules_version,
                )
            return "Error retrieving version", "Error retrieving version", "Error retrieving version"
    return (
        cached_db_version or "unknown",
        cached_software_version or "unknown",
        cached_amrrules_version or "unknown"
    )

def _wants_html(req):
    """Determines whether the client expects an HTML response (standard browser form) vs JSON (AJAX/API)."""
    if req.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return False
    if req.headers.get('Accept') == 'application/json':
        return False
    return req.accept_mimetypes.quality('text/html') > req.accept_mimetypes.quality('application/json')

def _render_index_page(error_message=None, form_data=None, status_code=200):
    """Renders index.html with version data, optionally showing an error message and prefilled form fields."""
    selected_org = form_data.get('organism') if form_data else None
    organism_select_options = organism_select(selected=selected_org)
    db_v, soft_v, amrrules_v = _get_versions()
    return render_template(
        'index.html',
        organism_select=organism_select_options,
        database_version=db_v,
        software_version=soft_v,
        amrrules_version=amrrules_v,
        organism_mapping=json.dumps(ORGANISM_MAPPING),
        amrrules_species=AMRRULES_SPECIES,
        error_message=error_message,
        form_data=form_data or {}
    ), status_code

@app.route("/")
def index():
    return _render_index_page()

@app.route("/docs")
def documentation():
    return render_template("documentation.html")

@app.errorhandler(404)
def page_not_found(error):
    return render_template('404.html', url=request.url), 404

def _validate_job_submission(request):
    """Validates the uploaded files, pasted sequences, and form data."""
    raw_nuc_paste = request.form.get('nuc_paste', '').strip()
    raw_prot_paste = request.form.get('prot_paste', '').strip()

    nuc_file = request.files.get('nuc_file')
    prot_file = request.files.get('prot_file')
    gff_file = request.files.get('gff_file')

    # Mutual exclusivity checks: cannot provide both file and pasted text for the same type
    if nuc_file and nuc_file.filename != '' and raw_nuc_paste:
        return ({'error': 'Provide either a nucleotide file or pasted sequence, not both.'}, 400), None
    if prot_file and prot_file.filename != '' and raw_prot_paste:
        return ({'error': 'Provide either a protein file or pasted sequence, not both.'}, 400), None

    # Handle pasted nucleotide sequence
    if (not nuc_file or nuc_file.filename == '') and raw_nuc_paste:
        if not raw_nuc_paste.startswith('>'):
            nuc_content = '>pasted_nucleotide\n' + raw_nuc_paste + '\n'
        else:
            nuc_content = raw_nuc_paste if raw_nuc_paste.endswith('\n') else raw_nuc_paste + '\n'
        nuc_file = FileStorage(
            stream=io.BytesIO(nuc_content.encode('utf-8')),
            filename='pasted_nucleotide.fasta',
            content_type='text/plain'
        )

    # Handle pasted protein sequence
    if (not prot_file or prot_file.filename == '') and raw_prot_paste:
        if not raw_prot_paste.startswith('>'):
            prot_content = '>pasted_protein\n' + raw_prot_paste + '\n'
        else:
            prot_content = raw_prot_paste if raw_prot_paste.endswith('\n') else raw_prot_paste + '\n'
        prot_file = FileStorage(
            stream=io.BytesIO(prot_content.encode('utf-8')),
            filename='pasted_protein.fasta',
            content_type='text/plain'
        )

    has_nuc = nuc_file and nuc_file.filename != ''
    has_prot = prot_file and prot_file.filename != ''

    if not has_nuc and not has_prot:
        return ({'error': 'No nucleotide or protein file provided.'}, 400), None

    if nuc_file and nuc_file.filename == '':
        return ({'error': 'No nucleotide file selected'}, 400), None
    if prot_file and prot_file.filename == '':
        return ({'error': 'No protein file selected'}, 400), None

    if has_nuc and has_prot:
        if not gff_file or gff_file.filename == '':
            return ({'error': 'A GFF file is required when providing both nucleotide and protein files.'}, 400), None

    if gff_file and gff_file.filename != '':
        if not has_prot:
            return ({'error': 'A protein file is required when providing a GFF file.'}, 400), None

    raw_job_name = request.form.get("job_name", "")
    job_name = raw_job_name.strip()
    if job_name:
        if len(job_name) > 100:
            return ({'error': 'Job name must be 100 characters or fewer.'}, 400), None
        if not re.fullmatch(r"[A-Za-z0-9 _-]+", job_name):
            return ({'error': 'Job name can only contain letters, numbers, spaces, underscores, and hyphens.'}, 400), None

    return None, {
        'nuc_file': nuc_file if has_nuc else None,
        'prot_file': prot_file if has_prot else None,
        'gff_file': gff_file if (gff_file and gff_file.filename != '') else None,
        'job_name': job_name if job_name else None
    }

def _save_and_upload_files(upload_folder, user_id, nuc_file, prot_file, gff_file):
    """Streams uploaded files directly to GCS and logs memory metrics."""
    mem_before = _get_memory_usage_mb()
    logging.info(f"Starting upload for user_id={user_id}. Initial RSS Memory: {mem_before:.2f} MB")

    sizes = {'nuc_size': 0, 'prot_size': 0, 'gff_size': 0}
    
    files_to_process = [
        (nuc_file, 'nuc_size'),
        (prot_file, 'prot_size'),
        (gff_file, 'gff_size')
    ]
    
    for file_obj, size_key in files_to_process:
        if file_obj and file_obj.filename:
            filename = secure_filename(file_obj.filename)
            
            # Calculate file size without saving to disk
            file_obj.seek(0, os.SEEK_END)
            sizes[size_key] = file_obj.tell()
            file_obj.seek(0)
            
            # Stream upload to GCS directly from memory/stream
            destination_path = os.path.join(user_id, filename)
            upload_to_gcs(BUCKET_NAME, file_obj, destination_path)
            logging.info(f"Streamed {filename} ({sizes[size_key]} bytes) to gs://{BUCKET_NAME}/{destination_path}")

    mem_after = _get_memory_usage_mb()
    total_mb = sum(sizes.values()) / (1024.0 * 1024.0)
    logging.info(f"Upload complete for user_id={user_id}. Total upload size: {total_mb:.2f} MB. Post-upload RSS Memory: {mem_after:.2f} MB")
            
    return sizes

def _create_firestore_record(user_id, job_name, gcs_uri, params, sizes, files, client_ip, upload_duration_seconds=None):
    """Creates the initial queued job record in Firestore."""
    db = get_firestore_client()
    doc_ref = db.collection("amr_jobs").document(user_id)
    
    total_size = sizes['nuc_size'] + sizes['prot_size'] + sizes['gff_size']
    
    doc_ref.set({
        "job_id": user_id,
        "job_name": job_name,
        "status": "Queued",
        "gcs_uri": gcs_uri,
        "parameters": params,
        "result_uri": None,
        "error_message": None,
        "created_at": datetime.now(timezone.utc),
        "expire_at": datetime.now(timezone.utc) + timedelta(days=90),
        "total_file_size_bytes": total_size,
        "nuc_file_size_bytes": sizes['nuc_size'],
        "prot_file_size_bytes": sizes['prot_size'],
        "gff_file_size_bytes": sizes['gff_size'],
        "nuc_filename": secure_filename(files['nuc_file'].filename) if files['nuc_file'] else None,
        "prot_filename": secure_filename(files['prot_file'].filename) if files['prot_file'] else None,
        "gff_filename": secure_filename(files['gff_file'].filename) if files['gff_file'] else None,
        "ip_address": client_ip,
        "upload_duration_seconds": upload_duration_seconds
    })


@app.route('/analyze', methods=['POST'])
@limiter.limit("5 per minute")
def analyze_file():
    """Endpoint to handle new AMRFinderPlus job submissions."""
    error_response, validated_data = _validate_job_submission(request)
    if error_response:
        if _wants_html(request):
            form_data = {
                'job_name': request.form.get('job_name', ''),
                'organism': request.form.get('organism', ''),
                'amrrules_organism': request.form.get('amrrules_organism', 'auto'),
                'annotation_format': request.form.get('annotation_format', 'standard'),
                'nuc_paste': request.form.get('nuc_paste', ''),
                'prot_paste': request.form.get('prot_paste', ''),
            }
            return _render_index_page(error_message=error_response[0].get('error'), form_data=form_data, status_code=error_response[1])
        return jsonify(error_response[0]), error_response[1]

    nuc_file = validated_data['nuc_file']
    prot_file = validated_data['prot_file']
    gff_file = validated_data['gff_file']
    job_name = validated_data['job_name']

    user_id = generate_user_id()
    upload_folder = os.path.join(app.config['UPLOAD_FOLDER_BASE'], user_id)
    os.makedirs(upload_folder, exist_ok=True)

    try:
        ALLOWED_ANNOTATION_FORMATS = {
            "bakta", "genbank", "microscope", "patric", "pgap", "prodigal",
            "prokka", "pseudomonasdb", "rast", "standard"
        }

        organism_value = None
        if 'organism' in request.form:
            form_org = request.form['organism']
            if form_org and form_org != 'None':  
                organism_value = re.sub(r'[^A-Za-z0-9_]', '', form_org)

        annotation_format = request.form.get('annotation_format', 'standard').strip()
        if annotation_format not in ALLOWED_ANNOTATION_FORMATS:
            annotation_format = "standard"

        upload_start = time.time()
        sizes = _save_and_upload_files(upload_folder, user_id, nuc_file, prot_file, gff_file)
        upload_duration_seconds = round(time.time() - upload_start, 2)

        main_filename = ""
        if nuc_file:
            main_filename = secure_filename(nuc_file.filename)
        elif prot_file:
            main_filename = secure_filename(prot_file.filename)
            
        gcs_uri = f"gs://{BUCKET_NAME}/{user_id}/{main_filename}"
        
        params = {
            "print_node": True, 
            "plus_flag": True, 
            "annotation_format": annotation_format,
            "has_nucleotide": bool(nuc_file),
            "has_protein": bool(prot_file)
        }
        if organism_value:
            params["organism"] = organism_value

        amrrules_org_input = request.form.get('amrrules_organism', 'auto').strip()
        resolved_amrrules_org = None
        if amrrules_org_input == 'auto':
            if organism_value and organism_value in ORGANISM_MAPPING:
                resolved_amrrules_org = ORGANISM_MAPPING[organism_value]
        elif amrrules_org_input and amrrules_org_input != 'none':
            resolved_amrrules_org = amrrules_org_input

        if resolved_amrrules_org:
            params["amrrules_organism"] = resolved_amrrules_org

        forwarded_for = request.headers.get('X-Forwarded-For')
        if forwarded_for:
            client_ip = forwarded_for.split(',')[0].strip()
        else:
            client_ip = get_remote_address()

        files_dict = {'nuc_file': nuc_file, 'prot_file': prot_file, 'gff_file': gff_file}
        _create_firestore_record(user_id, job_name, gcs_uri, params, sizes, files_dict, client_ip, upload_duration_seconds)

        message_data = {
            "job_id": user_id,
            "gcs_uri": gcs_uri,
            "parameters": params,
            "job_name": job_name,
            "nuc_filename": secure_filename(nuc_file.filename) if nuc_file else None,
            "prot_filename": secure_filename(prot_file.filename) if prot_file else None,
            "gff_filename": secure_filename(gff_file.filename) if gff_file else None
        }
        send_pubsub_message(json.dumps(message_data))

        if _wants_html(request):
            return redirect(f"/results/{user_id}", code=303)

        return jsonify({
            'result': "Files uploaded successfully. Analysis will begin shortly.",
            'user_id': user_id,
            'results_url': f"/results/{user_id}",
            'job_name': job_name
        }), 200
        
    except Exception as e:
        logging.error(f"Server Error in analyze_file: {str(e)}", exc_info=True)
        if _wants_html(request):
            form_data = {
                'job_name': request.form.get('job_name', ''),
                'organism': request.form.get('organism', ''),
                'amrrules_organism': request.form.get('amrrules_organism', 'auto'),
                'annotation_format': request.form.get('annotation_format', 'standard'),
                'nuc_paste': request.form.get('nuc_paste', ''),
                'prot_paste': request.form.get('prot_paste', ''),
            }
            return _render_index_page(error_message=f"Failed to submit job: {str(e)}", form_data=form_data, status_code=500)
        return jsonify({'error': f"Failed to submit job: {str(e)}"}), 500
        
    finally:
        if os.path.exists(upload_folder):
            try:
                shutil.rmtree(upload_folder, ignore_errors=True)
            except Exception as e:
                logging.error(f"Failed to clean up local upload folder {upload_folder}: {e}")


@app.route('/results/<job_id>')
def results_page(job_id):
    """Shareable results page for a specific job."""
    try:
        db = get_firestore_client()
        doc = db.collection("amr_jobs").document(job_id).get()
    except Exception as e:
        print(f"Error fetching job from Firestore: {e}")
        return render_template('404.html', url=request.url), 404

    if not doc.exists:
        return render_template('404.html', url=request.url), 404

    job_data = doc.to_dict()
    status = job_data.get("status", "Unknown")
    error_message = job_data.get("error_message", "")
    
    result_html = None
    stderr_available = False
    nucleotide_available = False
    protein_available = False
    amrrules_summary_available = False
    amrrules_interpreted_available = False
    amrrules_error = job_data.get("amrrules_error", None)
    
    if status == "Completed":
        try:
            storage_client = get_storage_client()
            bucket = storage_client.bucket(OUTPUT_BUCKET)
            blob = bucket.blob(f'results/{job_id}/results.tsv')
            try:
                result_html = tabulize(blob.download_as_bytes())
            except NotFound:
                # Job completed but result files have been cleaned up
                status = "Expired"

            prefix = f'results/{job_id}/'
            blobs = bucket.list_blobs(prefix=prefix)
            blob_names = {b.name for b in blobs}

            stderr_available = f'{prefix}stderr.txt' in blob_names
            nucleotide_available = f'{prefix}nucleotide.fna' in blob_names
            protein_available = f'{prefix}protein.faa' in blob_names
            amrrules_summary_available = (
                f'{prefix}amrrules_genome_summary.tsv' in blob_names or
                f'{prefix}amrrules_summary.tsv' in blob_names
            )
            amrrules_interpreted_available = f'{prefix}amrrules_interpreted.tsv' in blob_names
        except Exception as e:
            print(f"Error fetching results from GCS for completed job {job_id}: {e}")
    elif status == "Failed":
        try:
            storage_client = get_storage_client()
            bucket = storage_client.bucket(OUTPUT_BUCKET)
            blob = bucket.blob(f'results/{job_id}/stderr.txt')
            stderr_available = bool(blob.exists())
        except Exception as e:
            print(f"Error checking stderr for failed job {job_id}: {e}")

    # Calculate retention date (7 days after created_at)
    created_at = job_data.get("created_at")
    retention_date_str = "unknown"
    if created_at:
        try:
            if isinstance(created_at, str):
                try:
                    created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                except ValueError:
                    pass
            if hasattr(created_at, "strftime"):
                retention_date = created_at + timedelta(days=7)
                retention_date_str = retention_date.strftime("%Y-%m-%d")
        except Exception as e:
            print(f"Error calculating retention date: {e}")

    db_v = job_data.get("database_version") or "unknown"
    soft_v = job_data.get("software_version") or "unknown"
    amrrules_v = job_data.get("amrrules_version") or "unknown"

    parameters = job_data.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {}

    raw_organism = parameters.get("organism")
    organism = raw_organism if raw_organism and raw_organism != "None" else None

    raw_amrrules_org = parameters.get("amrrules_organism")
    amrrules_organism = raw_amrrules_org if raw_amrrules_org and raw_amrrules_org not in ("none", "None") else None

    annotation_format = parameters.get("annotation_format") or None
    raw_error_summary = job_data.get("error_summary")
    error_summary = raw_error_summary if isinstance(raw_error_summary, dict) else None

    return render_template(
        'results.html',
        job_id=job_id,
        job_name=job_data.get("job_name"),
        status=status,
        error_message=error_message,
        error_summary=error_summary,
        nuc_filename=job_data.get("nuc_filename"),
        prot_filename=job_data.get("prot_filename"),
        gff_filename=job_data.get("gff_filename"),
        annotation_format=annotation_format,
        organism=organism,
        amrrules_organism=amrrules_organism,
        result_html=result_html,
        stderr_available=stderr_available,
        nucleotide_available=nucleotide_available,
        protein_available=protein_available,
        amrrules_summary_available=amrrules_summary_available,
        amrrules_interpreted_available=amrrules_interpreted_available,
        amrrules_error=amrrules_error,
        created_at=job_data.get("created_at").isoformat() if hasattr(job_data.get("created_at"), "isoformat") else None,
        retention_date=retention_date_str,
        worker_version=job_data.get("worker_version") or "unknown",
        database_version=db_v,
        software_version=soft_v,
        amrrules_version=amrrules_v,
    )


@app.route('/get-results/<user_id>', methods=['GET'])
def return_results(user_id):
    """Returns the results of the analysis if they're available"""
    db = get_firestore_client()
    doc = db.collection("amr_jobs").document(user_id).get()

    if doc.exists:
        job_data = doc.to_dict()
        status = job_data.get("status", "Queued")
        if status == "Failed":
            storage_client = get_storage_client()
            bucket = storage_client.bucket(OUTPUT_BUCKET)
            stderr_available = bool(bucket.blob(f'results/{user_id}/stderr.txt').exists())
            error_msg = job_data.get("error_message", "Unknown error")
            resp_err = error_msg if "failed" in error_msg.lower() else f"Analysis failed: {error_msg}"
            raw_error_summary = job_data.get("error_summary")
            error_summary = raw_error_summary if isinstance(raw_error_summary, dict) else None
            return jsonify({
                'error': resp_err,
                'error_summary': error_summary,
                'stderr_available': stderr_available,
                'worker_version': job_data.get('worker_version', 'unknown'),
                'software_version': job_data.get('software_version'),
                'database_version': job_data.get('database_version'),
                'amrrules_version': job_data.get('amrrules_version'),
            }), 500
        if status in ("Queued", "Processing"):
            return jsonify({'status': status}), 200

    storage_client = get_storage_client()
    bucket = storage_client.bucket(OUTPUT_BUCKET)
    blob = bucket.blob(f'results/{user_id}/results.tsv')

    prefix = f'results/{user_id}/'
    blobs = bucket.list_blobs(prefix=prefix)
    blob_names = {b.name for b in blobs}

    stderr_available = f'{prefix}stderr.txt' in blob_names
    nucleotide_available = f'{prefix}nucleotide.fna' in blob_names
    protein_available = f'{prefix}protein.faa' in blob_names
    amrrules_summary_available = (
        f'{prefix}amrrules_genome_summary.tsv' in blob_names or
        f'{prefix}amrrules_summary.tsv' in blob_names
    )
    amrrules_interpreted_available = f'{prefix}amrrules_interpreted.tsv' in blob_names
    try:
        results = tabulize(blob.download_as_bytes())
        
        # Fetch job metadata for additional status fields
        job = doc.to_dict() if doc.exists else {}
        
        worker_version = job.get('worker_version', 'unknown')
        amrrules_error = job.get('amrrules_error', None)
        software_version = job.get('software_version')
        database_version = job.get('database_version')
        amrrules_version = job.get('amrrules_version')

        return jsonify({
            'result': results, 
            'user_id': user_id, 
            'stderr_available': stderr_available, 
            'nucleotide_available': nucleotide_available, 
            'protein_available': protein_available,
            'amrrules_summary_available': amrrules_summary_available,
            'amrrules_interpreted_available': amrrules_interpreted_available,
            'amrrules_error': amrrules_error,
            'worker_version': worker_version,
            'software_version': software_version,
            'database_version': database_version,
            'amrrules_version': amrrules_version
        }), 200
    except NotFound:
        if doc.exists:
            job_data = doc.to_dict()
            status = job_data.get("status", "Queued")
            if status == "Completed":
                # Job completed but result files have been cleaned up
                return jsonify({'status': 'Expired'}), 200

        return '', 204




def _serve_gcs_result_file(user_id, filename, mimetype, as_attachment=False):
    """Helper to serve files from the GCS output bucket."""
    try:
        storage_client = get_storage_client()
        bucket = storage_client.bucket(OUTPUT_BUCKET)
        blob = bucket.blob(f'results/{user_id}/{filename}')

        try:
            file_bytes = blob.download_as_bytes()
        except NotFound:
            return jsonify({'error': f'AMRFinderPlus {filename} is no longer available.'}), 404

        return send_file(
            io.BytesIO(file_bytes),
            as_attachment=as_attachment,
            download_name=secure_filename(filename) if as_attachment else None,
            mimetype=mimetype
        ), 200
    except Exception as e:
        logging.error(f"Error serving {filename}: {e}", exc_info=True)
        return jsonify({'error': f'Failed to retrieve {filename}.'}), 500

@app.route('/output/<user_id>')
def output(user_id):
    """Serves the results TSV file."""
    return _serve_gcs_result_file(user_id, 'results.tsv', 'text/plain')

@app.route('/stderr/<user_id>')
def stderr_output(user_id):
    """Serves the stderr text log."""
    return _serve_gcs_result_file(user_id, 'stderr.txt', 'text/plain')

@app.route('/nucleotide/<user_id>')
def nucleotide_output(user_id):
    """Serves the nucleotide FASTA output file."""
    return _serve_gcs_result_file(user_id, 'nucleotide.fna', 'text/plain')

@app.route('/protein/<user_id>')
def protein_output(user_id):
    """Serves the protein FASTA output file."""
    return _serve_gcs_result_file(user_id, 'protein.faa', 'text/plain')

def _render_tsv_table_view(user_id, filename_candidates, page_title):
    """Helper to serve an HTML table view of a TSV file with a download button, or raw download."""
    storage_client = get_storage_client()
    bucket = storage_client.bucket(OUTPUT_BUCKET)

    target_fn = None
    blob = None
    for fn in filename_candidates:
        b = bucket.blob(f'results/{user_id}/{fn}')
        if b.exists():
            target_fn = fn
            blob = b
            break

    if not blob:
        return render_template('404.html', url=request.url), 404

    if request.args.get('download') or request.args.get('raw'):
        return _serve_gcs_result_file(user_id, target_fn, 'text/plain', as_attachment=True)

    job_name = None
    worker_version = "unknown"
    try:
        db = get_firestore_client()
        doc = db.collection("amr_jobs").document(user_id).get()
        if doc.exists:
            job_data = doc.to_dict()
            job_name = job_data.get("job_name")
            worker_version = job_data.get("worker_version", "unknown")
    except Exception as e:
        logging.warning(f"Error fetching Firestore doc for {user_id}: {e}")

    try:
        tsv_bytes = blob.download_as_bytes()
        table_html = tabulize(tsv_bytes)
        return render_template(
            'table_view.html',
            page_title=page_title,
            job_id=user_id,
            job_name=job_name,
            filename=target_fn,
            table_html=table_html,
            worker_version=worker_version
        )
    except NotFound:
        return render_template('404.html', url=request.url), 404
    except Exception as e:
        logging.error(f"Error rendering table view for {user_id}: {e}", exc_info=True)
        return jsonify({'error': 'Failed to render table view.'}), 500

@app.route('/amrrules-summary/<user_id>')
@app.route('/amrrules-genome-summary/<user_id>')
def amrrules_summary_output(user_id):
    """Serves the AMRrules genome summary table view or TSV download."""
    return _render_tsv_table_view(
        user_id,
        ['amrrules_genome_summary.tsv', 'amrrules_summary.tsv'],
        'AMRrules Genome Summary'
    )

@app.route('/amrrules-interpreted/<user_id>')
def amrrules_interpreted_output(user_id):
    """Serves the AMRrules interpreted table view or TSV download."""
    return _render_tsv_table_view(
        user_id,
        ['amrrules_interpreted.tsv'],
        'AMRrules Interpreted Results'
    )

@app.route('/input/<job_id>/<filename>')
def input_file(job_id, filename):
    """Serve an input file from the GCS input bucket."""
    safe_name = secure_filename(filename)
    if not safe_name:
        return jsonify({'error': 'Invalid filename.'}), 400
    try:
        storage_client = get_storage_client()
        bucket = storage_client.bucket(BUCKET_NAME)
        blob = bucket.blob(f'{job_id}/{safe_name}')

        try:
            file_bytes = blob.download_as_bytes()
        except NotFound:
            return jsonify({'error': 'Input file is no longer available.'}), 404

        return send_file(
            io.BytesIO(file_bytes),
            as_attachment=True,
            download_name=safe_name,
            mimetype="application/octet-stream"
        ), 200
    except Exception as e:
        print(f"Error serving input file: {e}")
        return jsonify({'error': 'Failed to retrieve input file.'}), 500

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(app.static_folder, 'favicon.ico', mimetype='image/vnd.microsoft.icon')


def main():
    app.debug = os.environ.get('FLASK_DEBUG', '0').lower() in ['1', 'true']
    app.run(port=int(os.environ.get('PORT', 8080)))

if __name__ == "__main__":
    main()

# For testing:
# python -m venv .venv && source .venv/bin/activate
# python -m flask --app main run -p 9003
