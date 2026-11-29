// Guards the X-Forwarded-Host that Route Handlers send to the backend.
//
// The backend (api/owner_auth.py, AllowedHostMiddleware) checks Host and
// X-Forwarded-Host. A Route Handler rebuilds the request with fetch, so the
// backend sees the upstream name as Host; the original Host has to travel in
// X-Forwarded-Host (src/lib/forwardedHost.ts). A handler that talks to the
// backend without it leaves that check out for everything it relays.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const src = path.resolve(__dirname, '../src');

function loadTs(file) {
    const output = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
    const module = { exports: {} };
    new Function('module', 'exports', 'require', output)(module, module.exports, require);
    return module.exports;
}

function findRouteFiles(dir) {
    const found = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) found.push(...findRouteFiles(full));
        else if (/^route\.tsx?$/.test(entry.name)) found.push(full);
    }
    return found;
}

const { setForwardedHost } = loadTs(path.join(src, 'lib', 'forwardedHost.ts'));

// The incoming Host is forwarded.
{
    const outgoing = new Headers({ accept: 'application/json' });
    setForwardedHost(outgoing, new Headers({ host: 'localhost:3000' }));
    assert.equal(outgoing.get('x-forwarded-host'), 'localhost:3000');
    assert.equal(outgoing.get('accept'), 'application/json');
}

// A value the caller supplied is replaced, never kept.
{
    const incoming = new Headers({ host: 'somewhere.example:3000', 'x-forwarded-host': 'localhost:3000' });
    const outgoing = new Headers({ 'x-forwarded-host': 'localhost:3000' });
    setForwardedHost(outgoing, incoming);
    assert.equal(outgoing.get('x-forwarded-host'), 'somewhere.example:3000');
}

// Without an incoming Host the caller's value is still dropped.
{
    const outgoing = new Headers({ 'x-forwarded-host': 'localhost:3000' });
    setForwardedHost(outgoing, new Headers());
    assert.equal(outgoing.has('x-forwarded-host'), false);
}

// Every Route Handler that reaches the backend sets the header.
const routeFiles = findRouteFiles(path.join(src, 'app'));
const backendRoutes = routeFiles.filter(file => /resolveBackendOrigin|backend-origin/.test(fs.readFileSync(file, 'utf8')));
assert.ok(backendRoutes.length >= 3, `expected the backend-facing route handlers, found ${backendRoutes.length}`);
for (const file of backendRoutes) {
    const text = fs.readFileSync(file, 'utf8');
    assert.match(
        text,
        /setForwardedHost\(\s*headers\s*,\s*req\.headers\s*\)/,
        `${path.relative(src, file)} talks to the backend without setForwardedHost(headers, req.headers)`,
    );
}

console.log(`forwarded host: ${backendRoutes.length} backend-facing route handlers checked`);
