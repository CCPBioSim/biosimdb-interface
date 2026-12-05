const operations = {
    extract: {
        label: 'Extraction', active: 'extracting', done: 'metadata_ready',
        running: 'Extracting metadata…', completed: 'Extraction completed. Metadata is ready.',
        selector: '.extraction-status', statuses: new Map(),
    },
    submit: {
        label: 'Submission', active: 'submitting', done: 'submitted',
        running: 'Submitting to Invenio…', completed: 'Submission completed. Draft is ready.',
        selector: '.submission-status', statuses: new Map(),
    },
};
const interval = 3000;

function apiBase() {
    return new URL(window.ui.getConfigs().url, location.href).pathname.replace(
        /\/openapi\.json$/, ''
    );
}

function install() {
    const paths = Array.from(document.querySelectorAll('.opblock-post .opblock-summary-path'));
    for (const [action, operation] of Object.entries(operations)) {
        const body = paths.find(path => path.dataset.path.endsWith(`/api/${action}/{workflow_id}`))
            ?.closest('.opblock')?.querySelector('.opblock-body');
        if (!body || body.querySelector(operation.selector)) continue;
        const container = document.createElement('div');
        container.className = operation.selector.slice(1);
        body.append(container);
        for (const [id, state] of operation.statuses) render(operation, id, state);
    }
}

function render(operation, id, state) {
    const container = document.querySelector(operation.selector);
    if (!container) return;
    let row = Array.from(container.children).find(child => child.dataset.workflowId === id);
    if (!row) {
        row = document.createElement('div');
        row.dataset.workflowId = id;
        const progress = document.createElement('progress');
        progress.max = 1;
        progress.setAttribute('aria-label', `${operation.label} progress for ${id}`);
        const output = document.createElement('output');
        output.setAttribute('aria-live', 'polite');
        const link = document.createElement('a');
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'btn';
        retry.textContent = 'Check again';
        retry.addEventListener('click', () => poll(operation, id, operation.statuses.get(id)));
        row.append(progress, output, retry, link);
        container.append(row);
    }
    const [progress, output, retry, link] = row.children;
    progress.hidden = !state.running && !state.completed;
    progress.setAttribute('aria-label', state.progressLabel || `${operation.label} progress for ${id}`);
    if (state.completed) progress.value = 1;
    else if (typeof state.fraction === 'number') progress.value = state.fraction;
    else progress.removeAttribute('value');
    output.textContent = [`${id}: ${state.message}`, state.details, state.membership]
        .filter(Boolean).join('\n');
    retry.hidden = !state.retryable;
    link.hidden = !state.url;
    if (state.url) {
        link.href = state.url;
        link.textContent = state.url;
    }
    else link.removeAttribute('href');
}

function update(operation, id, state, changes) {
    if (operation.statuses.get(id) !== state) return false;
    Object.assign(state, changes);
    render(operation, id, state);
    return true;
}

function draftUrl(value) {
    if (typeof value !== 'string') return null;
    try {
        const url = new URL(value);
        return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
    } catch (error) {
        if (error.name !== 'TypeError') throw error;
        return null;
    }
}

function submissionDetails(result, id) {
    const data = result.progress;
    const steps = Array.isArray(data?.steps) ? data.steps : [];
    const currentIndex = steps.findIndex(step => step.id === data.current);
    const lines = steps.map((step, index) => {
        const done = result.stage === 'submitted' || (currentIndex >= 0 && index < currentIndex);
        const active = result.stage === 'submitting' && index === currentIndex;
        const fraction = active && step.id.startsWith('file:') &&
            typeof data.pct === 'number' && Number.isFinite(data.pct) &&
            data.pct >= 0 && data.pct <= 1 ? data.pct : null;
        const status = done ? (step.id.startsWith('file:') ? '100%' : 'completed')
            : active ? (fraction === null ? 'in progress' : `${Math.round(fraction * 100)}%`)
            : 'pending';
        return `${step.label}: ${status}${active && data.detail ? ` — ${data.detail}` : ''}`;
    });
    const step = currentIndex >= 0 ? steps[currentIndex] : null;
    const fraction = result.stage === 'submitting' && step?.id.startsWith('file:') &&
        typeof data.pct === 'number' && Number.isFinite(data.pct) &&
        data.pct >= 0 && data.pct <= 1 ? data.pct : null;
    return {
        details: lines.join('\n'),
        fraction,
        progressLabel: fraction === null ? null : `${step.label} progress for ${id}`,
        membership: result.membership_message ||
            (result.membership ? `Membership status: ${result.membership}` : ''),
    };
}

async function poll(operation, id, state) {
    if (operation.statuses.get(id) !== state) return;
    if (!state.running && !update(operation, id, state, {
        running: true, completed: false, retryable: false, url: null,
        message: `Checking ${operation.label.toLowerCase()} status…`,
    })) return;
    try {
        const token = window.ui.authSelectors.authorized().toJS().bearerAuth?.value;
        if (!token) {
            update(operation, id, state, {
                running: false, retryable: true,
                message: 'Authorization is required. Authorize and check again.',
            });
            return;
        }
        const response = await fetch(`${apiBase()}/status/${encodeURIComponent(id)}`, {
            headers: { Authorization: `Bearer ${token}` },
            cache: 'no-store',
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const result = await response.json();
        const details = operation === operations.submit ? submissionDetails(result, id) : {};
        if (result.stage === operation.active) {
            if (update(operation, id, state, { ...details, message: operation.running })) {
                state.timer = setTimeout(() => poll(operation, id, state), interval);
            }
        } else if (result.stage === operation.done) {
            const url = operation === operations.submit ? draftUrl(result.record_url) : null;
            const message = operation === operations.submit && !url
                ? 'Submission completed, but the draft URL is unavailable. Check workflow status.'
                : operation.completed;
            update(operation, id, state, { ...details, running: false, completed: true, message, url });
        } else if (result.stage === 'failed') {
            update(operation, id, state, {
                ...details, running: false, message: `${operation.label} failed: ${result.error || 'Check server logs.'}`,
            });
        } else if (typeof result.stage === 'string') {
            update(operation, id, state, {
                ...details, running: false, message: `Workflow is now ${result.stage}; check its status for details.`,
            });
        } else {
            throw new Error('Invalid status response');
        }
    } catch (error) {
        update(operation, id, state, {
            running: false, retryable: true,
            message: `Could not check ${operation.label.toLowerCase()} status (${error.message}). Check again.`,
        });
    }
}

window.trackWorkflowResponse = response => {
    if (response.status !== 202 || typeof response.url !== 'string') return;
    const url = new URL(response.url, location.href);
    if (url.origin !== location.origin) return;
    for (const [action, operation] of Object.entries(operations)) {
        const prefix = `${apiBase()}/${action}/`;
        if (!url.pathname.startsWith(prefix)) continue;
        const id = url.pathname.slice(prefix.length);
        if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id)) return;
        const previous = operation.statuses.get(id);
        if (previous?.timer) clearTimeout(previous.timer);
        const state = {};
        operation.statuses.set(id, state);
        install();
        poll(operation, id, state);
        return;
    }
};

new MutationObserver(install).observe(document.getElementById('swagger-ui-container'), {
    childList: true, subtree: true,
});
