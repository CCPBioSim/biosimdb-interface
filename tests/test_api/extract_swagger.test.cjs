const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(
    __dirname, '../../biosimdb_interface/static/js/api/workflow_status_swagger.js'
), 'utf8');
const id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const otherId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';

class Element {
    constructor() {
        this.children = [];
        this.dataset = {};
        this.attributes = {};
    }
    append(...children) { this.children.push(...children); }
    setAttribute(name, value) { this.attributes[name] = value; }
    removeAttribute(name) {
        delete this.attributes[name];
        if (name === 'value') delete this.value;
    }
    addEventListener(name, callback) { this[name] = callback; }
    querySelector(selector) {
        return this.children.find(child => `.${child.className}` === selector);
    }
}

function setup() {
    let token = 'token';
    const bodies = { extract: new Element(), submit: new Element() };
    const document = {
        createElement: () => new Element(),
        querySelectorAll: () => Object.entries(bodies).map(([action, body]) => ({
            dataset: { path: `/biosimdb/api/${action}/{workflow_id}` },
            closest: () => ({ querySelector: () => body }),
        })),
        querySelector: selector => Object.values(bodies).map(body => body.querySelector(selector)).find(Boolean),
        getElementById: () => new Element(),
    };
    const window = {
        ui: {
            getConfigs: () => ({ url: '/biosimdb/api/openapi.json' }),
            authSelectors: { authorized: () => ({
                toJS: () => token ? { bearerAuth: { value: token } } : {},
            }) },
        },
    };
    const requests = [];
    const timers = [];
    const context = {
        window, document, URL,
        location: { href: 'http://localhost/biosimdb/api/docs', origin: 'http://localhost' },
        fetch: (url, options) => new Promise((resolve, reject) => {
            requests.push({ url, options, resolve, reject });
        }),
        setTimeout: callback => { timers.push(callback); return timers.length; },
        clearTimeout: () => {},
        MutationObserver: class { observe() {} },
    };
    vm.runInNewContext(script, context);
    return {
        bodies, requests, timers,
        setToken(value) { token = value; },
        track(workflowId = id, action = 'extract') {
            window.trackWorkflowResponse({
                status: 202,
                url: `http://localhost/biosimdb/api/${action}/${workflowId}`,
            });
        },
        row(workflowId = id, action = 'extract') {
            return bodies[action].children[0].children.find(row => row.dataset.workflowId === workflowId);
        },
    };
}

async function respond(request, result, ok = true) {
    request.resolve({ ok, status: ok ? 200 : 503, json: async () => result });
    await new Promise(resolve => setImmediate(resolve));
}

test('polls extraction and shows completion without a fabricated percentage', async () => {
    const ui = setup();
    ui.track();
    assert.equal(ui.requests[0].url, `/biosimdb/api/status/${id}`);
    assert.equal(ui.requests[0].options.headers.Authorization, 'Bearer token');
    await respond(ui.requests[0], { stage: 'extracting' });
    const [progress, output] = ui.row().children;
    assert.equal(progress.hidden, false);
    assert.equal(progress.attributes.value, undefined);
    assert.match(output.textContent, /Extracting/);
    ui.timers.shift()();
    await respond(ui.requests[1], { stage: 'metadata_ready' });
    assert.equal(progress.value, 1);
    assert.match(output.textContent, /Extraction completed/);
});

test('tracks separate failures and permits retry after polling errors or re-extraction', async () => {
    const ui = setup();
    ui.track();
    await respond(ui.requests[0], { stage: 'failed', error: 'Bad topology' });
    ui.track(otherId);
    await respond(ui.requests[1], {}, false);
    assert.match(ui.row().children[1].textContent, /Bad topology/);
    assert.equal(ui.row(otherId).children[2].hidden, false);

    ui.track(otherId);
    await respond(ui.requests[2], {}, false);
    ui.row(otherId).children[2].click();
    await respond(ui.requests[3], { stage: 'metadata_ready' });
    assert.match(ui.row(otherId).children[1].textContent, /Extraction completed/);
});

test('requires authorization and ignores obsolete poll responses', async () => {
    const ui = setup();
    ui.setToken('');
    ui.track();
    assert.match(ui.row().children[1].textContent, /Authorization is required/);
    ui.setToken('token');
    ui.row().children[2].click();
    ui.track();
    await respond(ui.requests[1], { stage: 'metadata_ready' });
    await respond(ui.requests[0], { stage: 'failed', error: 'Old result' });
    assert.match(ui.row().children[1].textContent, /Extraction completed/);
});

test('submission polls independently and links to the completed draft', async () => {
    const ui = setup();
    ui.track(id);
    ui.track(id, 'submit');
    await respond(ui.requests[0], { stage: 'metadata_ready' });
    await respond(ui.requests[1], { stage: 'submitting' });
    const [progress, output, , link] = ui.row(id, 'submit').children;
    assert.equal(progress.hidden, false);
    assert.equal(progress.attributes.value, undefined);
    assert.equal(link.hidden, true);
    assert.match(output.textContent, /Submitting/);
    ui.timers.shift()();
    await respond(ui.requests[2], {
        stage: 'submitted', record_url: 'https://invenio.example/uploads/42',
    });
    assert.equal(progress.value, 1);
    assert.equal(link.hidden, false);
    assert.equal(link.href, 'https://invenio.example/uploads/42');
    assert.equal(link.textContent, 'https://invenio.example/uploads/42');
    assert.match(output.textContent, /Submission completed/);
    assert.match(ui.row().children[1].textContent, /Extraction completed/);
});

test('submission reports failures, permits poll retry and rejects unsafe draft links', async () => {
    const ui = setup();
    ui.track(id, 'submit');
    await respond(ui.requests[0], {}, false);
    const [, output, retry, link] = ui.row(id, 'submit').children;
    assert.equal(retry.hidden, false);
    retry.click();
    await respond(ui.requests[1], { stage: 'failed', error: 'Check the Invenio dashboard' });
    assert.match(output.textContent, /Submission failed: Check the Invenio dashboard/);
    assert.equal(link.hidden, true);
    ui.track(id, 'submit');
    await respond(ui.requests[2], { stage: 'submitted', record_url: 'javascript:alert(1)' });
    assert.equal(link.hidden, true);
    assert.match(output.textContent, /draft URL is unavailable/);
});

test('submission displays file percentages, review status and invitation message', async () => {
    const ui = setup();
    const steps = [
        { id: 'draft', label: 'Creating draft record' },
        { id: 'file:top.gro', label: 'Uploading top.gro' },
        { id: 'file:traj.xtc', label: 'Uploading traj.xtc' },
        { id: 'review', label: 'Submitting draft to BioSimDB' },
    ];
    const membership = 'Invited. Check your email or Invenio > My dashboard > Requests.';
    ui.track(id, 'submit');
    await respond(ui.requests[0], {
        stage: 'submitting', membership: 'invited', membership_message: membership,
        progress: { steps, current: 'file:top.gro', pct: 0.4, detail: 'Sending data' },
    });
    const [bar, output] = ui.row(id, 'submit').children;
    assert.equal(bar.value, 0.4);
    assert.match(bar.attributes['aria-label'], /Uploading top.gro/);
    assert.match(output.textContent, /Uploading top.gro: 40%/);
    assert.match(output.textContent, /Uploading traj.xtc: pending/);
    assert.match(output.textContent, /My dashboard > Requests/);
    ui.timers.shift()();
    await respond(ui.requests[1], {
        stage: 'submitting', membership: 'invited', membership_message: membership,
        progress: { steps, current: 'review', pct: null, detail: 'Submitting for review' },
    });
    assert.equal(bar.value, undefined);
    assert.match(output.textContent, /Uploading top.gro: 100%/);
    assert.match(output.textContent, /Uploading traj.xtc: 100%/);
    assert.match(output.textContent, /Submitting draft to BioSimDB: in progress/);
    ui.timers.shift()();
    await respond(ui.requests[2], {
        stage: 'submitted', membership: 'invited', membership_message: membership,
        record_url: 'https://invenio.example/uploads/42',
        progress: { steps, current: 'review', pct: null, detail: '' },
    });
    assert.equal(bar.value, 1);
    assert.match(output.textContent, /Submitting draft to BioSimDB: completed/);
    assert.match(output.textContent, /Check your email/);
});
