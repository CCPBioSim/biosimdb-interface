const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(
    __dirname, '../../biosimdb_interface/static/js/api/chunked_swagger.js'
), 'utf8').replace(/^import .*;\n/, '');
const id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';

function setup({ resume = false, rejectClipboard = false, failConfig = false } = {}) {
    let copied;
    const saved = new Map();
    const file = name => ({
        name, size: 1,
        slice: () => ({ size: 1, arrayBuffer: async () => new ArrayBuffer(1) }),
    });
    const body = {
        form: null,
        querySelector: () => body.form,
        prepend: form => { body.form = form; },
    };
    const document = {
        querySelectorAll: () => [{
            dataset: { path: '/biosimdb/api/upload' },
            closest: () => ({ classList: { add() {} }, querySelector: () => body }),
        }],
        querySelector: () => body.form,
        getElementById: () => ({}),
        createElement: () => {
            const field = {
                value: '', focus() { this.focused = true; }, select() { this.selected = true; },
            };
            const nodes = {
                button: { disabled: false }, output: {}, progress: {},
                '.workflow-id': {}, '[name="workflow_id"]': field,
                '.copy-status': {},
                '.copy-workflow-id': { addEventListener: (_, fn) => { nodes.copy = fn; } },
            };
            return {
                elements: { topology: { files: [file('top.gro')] },
                    trajectories: { files: [file('traj.xtc')] } },
                nodes, querySelector: selector => nodes[selector],
                addEventListener() {},
            };
        },
    };
    const storageKey = 'biosimdb-chunk-upload:/biosimdb/api/docs';
    if (resume) saved.set(storageKey, JSON.stringify({ id, signature: '00' }));
    const requests = [];
    const context = {
        document, location: { pathname: '/biosimdb/api/docs', href: 'http://localhost/biosimdb/api/docs' },
        window: { ui: {
            authSelectors: { authorized: () => ({ toJS: () => ({ bearerAuth: { value: 'test' } }) }) },
            getConfigs: () => ({ url: '/biosimdb/api/openapi.json' }),
        } },
        navigator: { clipboard: { writeText: async value => {
            if (rejectClipboard) throw new Error('denied');
            copied = value;
        } } },
        localStorage: {
            getItem: key => saved.get(key),
            setItem: (key, value) => saved.set(key, value),
            removeItem: key => saved.delete(key),
        },
        crypto: { subtle: { digest: async () => new Uint8Array([0]).buffer } },
        URL, URLSearchParams, TextEncoder, Uint8Array,
        MutationObserver: class { observe() {} },
        uploadChunks: async () => {},
        fetch: async url => {
            requests.push(url);
            let result;
            let status = 200;
            if (url.includes('action=config')) {
                status = failConfig ? 503 : 200;
                result = { chunk_size: 10 };
            }
            else if (url.includes('action=status')) { status = 404; result = {}; }
            else if (url.includes('/status/')) result = { workflow_id: id };
            else if (url.includes('action=start')) result = {
                session_id: id, files: [{ received: [] }, { received: [] }],
            };
            else if (url.includes('action=complete')) result = { workflow_id: id };
            else throw new Error(`Unexpected request: ${url}`);
            return { ok: status === 200, status, headers: { get: () => 'application/json' },
                json: async () => result };
        },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    return {
        body, requests, saved, storageKey,
        copied: () => copied,
        failConfig: () => { failConfig = true; },
        upload: () => vm.runInContext('upload(document.querySelector(".chunk-upload"))', context),
        reopen: () => { body.form = null; vm.runInContext('install()', context); },
    };
}

test('completed upload exposes the ID for copying and retains it on reopen', async () => {
    const ui = setup();
    assert.equal(ui.body.form.nodes['.workflow-id'].hidden, true);
    await ui.upload();
    assert.equal(ui.body.form.nodes['[name="workflow_id"]'].value, id);
    assert.equal(ui.body.form.nodes['.workflow-id'].hidden, false);
    await ui.body.form.nodes.copy();
    assert.equal(ui.copied(), id);
    ui.reopen();
    assert.equal(ui.body.form.nodes['[name="workflow_id"]'].value, id);
});

test('recovered completed upload exposes its ID and supports manual copy', async () => {
    const ui = setup({ resume: true, rejectClipboard: true });
    await ui.upload();
    assert.ok(ui.requests.some(url => url.includes('/status/')));
    assert.equal(ui.body.form.nodes['[name="workflow_id"]'].value, id);
    assert.equal(ui.saved.has(ui.storageKey), false);
    await ui.body.form.nodes.copy();
    assert.equal(ui.body.form.nodes['[name="workflow_id"]'].selected, true);
    assert.match(ui.body.form.nodes['.copy-status'].textContent, /Select and copy/);
});

test('a new upload hides the old ID even if the new attempt fails', async () => {
    const ui = setup();
    await ui.upload();
    assert.equal(ui.body.form.nodes['[name="workflow_id"]'].value, id);
    ui.failConfig();
    await ui.upload();
    assert.equal(ui.body.form.nodes['.workflow-id'].hidden, true);
    assert.match(ui.body.form.nodes.output.textContent, /HTTP 503/);
});
