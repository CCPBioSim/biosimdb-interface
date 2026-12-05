import { uploadChunks } from '../uploads/chunked_upload.js';

const storageKey = `biosimdb-chunk-upload:${location.pathname}`;
let lastWorkflowId = '';

function showWorkflowId(id) {
    lastWorkflowId = id;
    const form = document.querySelector('.chunk-upload');
    if (!form) return;
    form.querySelector('.workflow-id').hidden = !id;
    form.querySelector('[name="workflow_id"]').value = id;
    form.querySelector('.copy-status').textContent = '';
}

function completeUpload(output, id) {
    if (typeof id !== 'string' || !id) throw new Error('The server did not return a workflow ID.');
    output.textContent = `Upload complete. Workflow ID: ${id}`;
    showWorkflowId(id);
}

function install() {
    const operation = Array.from(document.querySelectorAll('.opblock-post .opblock-summary-path'))
        .find(path => path.dataset.path.endsWith('/api/upload'))?.closest('.opblock');
    const body = operation?.querySelector('.opblock-body');
    if (!body) return;
    operation.classList.add('chunked-upload-operation');
    if (body.querySelector('.chunk-upload')) return;
    const form = document.createElement('form');
    form.className = 'chunk-upload';
    form.innerHTML = `
        <label>Topology <input name="topology" type="file" required></label>
        <label>Trajectories <input name="trajectories" type="file" multiple required></label>
        <button class="btn execute" type="submit">Upload</button>
        <progress value="0" max="100" aria-label="Upload progress"></progress>
        <output aria-live="polite"></output>
        <div class="workflow-id" hidden>
            <label>Workflow ID <input name="workflow_id" type="text" readonly></label>
            <button class="btn copy-workflow-id" type="button">Copy workflow ID</button>
            <span class="copy-status" role="status"></span>
        </div>`;
    body.prepend(form);
    showWorkflowId(lastWorkflowId);
    form.querySelector('.copy-workflow-id').addEventListener('click', async () => {
        const field = form.querySelector('[name="workflow_id"]');
        const status = form.querySelector('.copy-status');
        try {
            if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable');
            await navigator.clipboard.writeText(field.value);
            status.textContent = 'Copied.';
        } catch (error) {
            field.focus();
            field.select();
            status.textContent = 'Copy unavailable. Select and copy the workflow ID.';
        }
    });
    form.addEventListener('submit', event => {
        event.preventDefault();
        upload(form);
    });
}

new MutationObserver(install).observe(document.getElementById('swagger-ui-container'), {
    childList: true, subtree: true,
});
install();

async function upload(form) {
    const button = form.querySelector('button');
    const output = form.querySelector('output');
    const progress = form.querySelector('progress');
    const token = window.ui.authSelectors.authorized().toJS().bearerAuth?.value;
    const files = [form.elements.topology.files[0], ...form.elements.trajectories.files];
    if (!token) {
        output.textContent = 'Use Authorize to enter your bearer token first.';
        return;
    }
    showWorkflowId('');
    button.disabled = true;
    progress.value = 0;
    const base = new URL(window.ui.getConfigs().url, location.href).pathname.replace(
        /\/openapi\.json$/, ''
    );
    const request = async (path, options = {}) => {
        const headers = { Authorization: `Bearer ${token}`, ...options.headers };
        const response = await fetch(`${base}${path}`, { ...options, headers });
        const isJson = response.headers.get('content-type')?.includes('application/json');
        const result = isJson ? await response.json() : null;
        if (!response.ok) {
            const error = new Error(result?.error || `HTTP ${response.status}`);
            error.status = response.status;
            throw error;
        }
        if (!result) throw new Error('The server returned an invalid response.');
        return result;
    };
    try {
        if (!crypto.subtle) throw new Error('Chunked upload requires HTTPS or localhost.');
        const { chunk_size: chunkSize } = await request('/upload?action=config', { method: 'POST' });
        const manifest = [];
        for (const file of files) {
            const hashes = [];
            for (let offset = 0; offset < file.size; offset += chunkSize) {
                output.textContent = `Checking ${file.name}: ${Math.round(100 * offset / file.size)}%`;
                const bytes = await file.slice(offset, offset + chunkSize).arrayBuffer();
                const digest = await crypto.subtle.digest('SHA-256', bytes);
                hashes.push(Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join(''));
            }
            manifest.push({ name: file.name, size: file.size, hashes });
        }
        const payload = { topology: manifest[0], trajectories: manifest.slice(1) };
        const keyData = new TextEncoder().encode(JSON.stringify({ chunkSize, payload }));
        const digest = await crypto.subtle.digest('SHA-256', keyData);
        const signature = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, '0')).join('');
        const previous = JSON.parse(localStorage.getItem(storageKey) || 'null');
        let session;
        if (previous?.signature === signature) {
            try {
                session = await request(`/upload?action=status&session_id=${encodeURIComponent(previous.id)}`, { method: 'POST' });
            } catch (error) {
                if (error.status !== 404) throw error;
                try {
                    const status = await request(`/status/${previous.id}`);
                    completeUpload(output, status.workflow_id);
                    localStorage.removeItem(storageKey);
                    return;
                } catch (statusError) {
                    if (statusError.status !== 404) throw statusError;
                }
            }
        }
        if (!session) {
            session = await request('/upload?action=start', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            localStorage.setItem(storageKey, JSON.stringify({ id: session.session_id, signature }));
        }
        const total = files.reduce((sum, file) => sum + file.size, 0);
        let sent = 0;
        for (let i = 0; i < files.length; i++) {
            const file = files[i];
            const info = session.files[i];
            for (const index of info.received) {
                sent += Math.min(chunkSize, file.size - index * chunkSize);
            }
            const update = () => {
                progress.value = 100 * sent / total;
                output.textContent = `Uploading: ${Math.floor(progress.value)}%`;
            };
            update();
            await uploadChunks(
                { total_chunks: manifest[i].hashes.length, received: info.received },
                async index => {
                    const start = index * chunkSize;
                    const blob = file.slice(start, start + chunkSize);
                    const query = new URLSearchParams({
                        action: 'chunk', session_id: session.session_id,
                        upload_id: info.upload_id, index: String(index),
                    });
                    await request(`/upload?${query}`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/octet-stream' },
                        body: blob,
                    });
                    sent += blob.size;
                    update();
                },
                () => {},
                1,
            );
        }
        output.textContent = 'Upload sent; validating files…';
        const result = await request(`/upload?action=complete&session_id=${encodeURIComponent(session.session_id)}`, { method: 'POST' });
        completeUpload(output, result.workflow_id);
        localStorage.removeItem(storageKey);
    } catch (error) {
        output.textContent = `${error.message}\nSelect the same files and retry to resume.`;
    } finally {
        button.disabled = false;
    }
}
