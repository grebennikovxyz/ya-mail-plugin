const assert = require('node:assert/strict');
const { test } = require('node:test');
const { YaMa } = require('../dist/nodes/YaMa/YaMa.node.js');
const { YaMaApi } = require('../dist/credentials/YaMaApi.credentials.js');
const node = new YaMa();
function context(items, toolReply, url = 'https://gateway.example/mcp', tolerate = false) {
  const calls = [];
  return {
    calls,
    getInputData: () => items,
    getNode: () => ({ name: 'Яндекс Почта' }),
    continueOnFail: () => tolerate,
    getNodeParameter: (key, i) => items[i][key],
    getCredentials: async () => ({ url, token: 'fixture' }),
    helpers: {
      httpRequestWithAuthentication: async (name, options) => {
        assert.equal(name, 'yaMaApi');
        assert.equal(options.disableFollowRedirect, true);
        calls.push(options.body);
        const { method, id } = options.body;
        if (method === 'initialize') return { id, result: { protocolVersion: '2025-11-25' } };
        if (method === 'notifications/initialized') return;
        return { id, result: toolReply };
      },
    },
  };
}
test('n8n package registers its node, credentials and all operations', () => {
  const catalog = require('../nodes/YaMa/catalog.json');
  for (const name of ['preview_label', 'apply_label', 'label_status', 'search_email_ids']) {
    assert.ok(catalog[name]);
  }
  assert.equal(catalog.whats_new, undefined);
  assert.ok(Object.values(catalog).every((tool) => tool.fields.every((field) => field.name !== 'direct_question')));
  const pkg = require('../package.json');
  assert.equal(require('../' + pkg.n8n.nodes[0]).YaMa, YaMa);
  assert.equal(require('../' + pkg.n8n.credentials[0]).YaMaApi, YaMaApi);
  assert.equal(new YaMaApi().properties[1].typeOptions.password, true);
  assert.equal(new Set(node.description.properties[0].options.map((o) => o.value)).size, Object.keys(require('../nodes/YaMa/catalog.json')).length);
});
test('poll keeps receipt and never auto-acknowledges', async () => {
  const ctx = context(
    [
      {
        operation: 'poll_new',
        poll_new_feed: 'morning',
        poll_new_account: 'qa@example.org',
        poll_new_folder: 'INBOX',
        poll_new_limit: 1,
        poll_new_include_existing: false,
      },
    ],
    { content: [{ type: 'text', text: '{"receipt":"batch","messages":[]}' }] },
  );
  const [items] = await node.execute.call(ctx);
  assert.equal(items[0].json.result.receipt, 'batch');
  assert.deepEqual(
    ctx.calls.map((r) => r.method),
    ['initialize', 'notifications/initialized', 'tools/call'],
  );
  assert.deepEqual(ctx.calls[2].params.arguments, {
    account: 'qa@example.org',
    feed: 'morning',
    folder: 'INBOX',
    limit: 1,
    include_existing: false,
  });
});
test('batch results keep item links and singleton lists', async () => {
  const ctx = context(
    [
      { operation: 'list_folders', list_folders_account: 'a@example.org' },
      { operation: 'list_folders', list_folders_account: 'b@example.org' },
    ],
    { content: [{ type: 'text', text: '{"folder":"INBOX"}' }] },
  );
  const [items] = await node.execute.call(ctx);
  assert.deepEqual(
    items.map((x) => x.pairedItem.item),
    [0, 1],
  );
  assert.deepEqual(items[1].json.result, [{ folder: 'INBOX' }]);
});
test('failed tools never become successes and insecure URLs are rejected before auth', async () => {
  const ctx = context(
    [{ operation: 'list_accounts' }],
    { isError: true, content: [{ type: 'text', text: 'Access denied' }] },
    undefined,
    true,
  );
  assert.match((await node.execute.call(ctx))[0][0].json.error, /Access denied/);
  const bad = context([{ operation: 'list_accounts' }], {}, 'http://bad.example/mcp', true);
  assert.match((await node.execute.call(bad))[0][0].json.error, /HTTPS/);
  assert.equal(bad.calls.length, 0);
});
test('structured list results retain their array shape', async () => {
  const folders = [{ folder: 'INBOX' }];
  const ctx = context([{ operation: 'list_folders', list_folders_account: 'a@example.org' }], {
    structuredContent: { result: folders },
  });
  const [items] = await node.execute.call(ctx);
  assert.deepEqual(items[0].json.result, folders);
});

test('preserves all addresses and thread previews in structured replies', async () => {
  const refs = [1, 2].map(uid => ({ account: 'qa@example.org', folder: 'INBOX', validity: 1, uid }));
  for (const [item, value] of [
    [{ operation: 'list_sending_addresses' }, { addresses: [{ email: 'a@example.org' }, { email: 'b@example.org' }], source: 'connected_mailboxes' }],
    [{ operation: 'read_threads', read_threads_refs: JSON.stringify(refs) }, { threads: refs.map(ref => ({ messages: [{ref}] })) }],
  ]) {
    const ctx = context([item], { structuredContent: value });
    const [items] = await node.execute.call(ctx);
    assert.deepEqual(items[0].json.result, value);
    if (value.threads) assert.deepEqual(ctx.calls[2].params.arguments.refs, refs);
  }
});

test('cleanup retains server retention unless the owner supplies days', async () => {
  const days = node.description.properties.find(p => p.name === 'cleanup_folder_days');
  assert.equal(days.default, '');
  const item = { operation: 'cleanup_folder', cleanup_folder_account: 'qa@example.org',
    cleanup_folder_role: 'drafts', cleanup_folder_days: days.default };
  const ctx = context([item, { ...item, cleanup_folder_days: '5' }], { structuredContent: {} });
  await node.execute.call(ctx);
  assert.equal(Object.hasOwn(ctx.calls[2].params.arguments, 'days'), false);
  assert.equal(ctx.calls[5].params.arguments.days, 5);
});

test('version checks preserve the setting unless explicitly changed', async () => {
  const automatic = node.description.properties.find(p => p.name === 'check_plugin_updates_automatic');
  const rows = [automatic.default, 'on', 'off'].map(value => ({
    operation: 'check_plugin_updates', check_plugin_updates_refresh: true,
    check_plugin_updates_automatic: value,
  }));
  const ctx = context(rows, { structuredContent: {} });
  await node.execute.call(ctx);
  assert.deepEqual(ctx.calls.filter(c => c.method === 'tools/call').map(c => c.params.arguments), [
    { refresh: true }, { refresh: true, automatic: true }, { refresh: true, automatic: false },
  ]);
});

function trigger() {
  const entry = require('../package.json').n8n.nodes.find(p => p.endsWith('/YaMaTrigger.node.js'));
  assert.ok(entry, 'Polling trigger must be registered in the installed package');
  const { YaMaTrigger } = require('../' + entry);
  const trigger = new YaMaTrigger();
  assert.equal(trigger.description.polling, true);
  return trigger;
}

const params = { account: 'qa@example.org', feed: 'orders', folder: 'INBOX', limit: 25, include_existing: false };
const batch = {
  messages: [{ ref: { account: params.account, folder: 'INBOX', validity: 2, uid: 19 } }],
  receipt: 'batch-A', has_more: true, start_after_uid: 18, folder: 'INBOX', feed: 'orders',
};
function pollContext(reply, input = params) {
  const ctx = context([], reply);
  ctx.getNodeParameter = key => input[key];
  return ctx;
}

test('trigger re-emits a pending batch until the workflow explicitly acknowledges it', async () => {
  const source = trigger();
  const ctx = pollContext({ structuredContent: batch });
  const first = await source.poll.call(ctx);
  const second = await source.poll.call(ctx);
  assert.deepEqual(first, [[{ json: { ...batch, account: params.account } }]]);
  assert.deepEqual(second, first);
  assert.deepEqual(ctx.calls.filter(c => c.method === 'tools/call').map(c => c.params),
    [{ name: 'poll_new', arguments: params }, { name: 'poll_new', arguments: params }]);
  const ack = context([{ operation: 'acknowledge_batch',
    ...Object.fromEntries(['account','folder','feed','receipt'].map(k => ['acknowledge_batch_' + k, first[0][0].json[k]])),
  }], { structuredContent: { advanced: true } });
  await node.execute.call(ack);
  assert.deepEqual(ack.calls[2].params, { name: 'acknowledge_batch', arguments: {
    account: 'qa@example.org', folder: 'INBOX', feed: 'orders', receipt: 'batch-A',
  } });
});

test('trigger skips idle polls but emits receipts when a pending batch was emptied', async () => {
  const source = trigger();
  const empty = { ...batch, messages: [], receipt: null, has_more: false };
  assert.equal(await source.poll.call(pollContext({ structuredContent: empty })), null);
  const removed = { ...empty, receipt: 'batch-A' };
  const result = await source.poll.call(pollContext({ content: [{ type: 'text', text: JSON.stringify(removed) }] }));
  assert.deepEqual(result, [[{ json: { ...removed, account: params.account } }]]);
});

test('trigger fails closed on missing receipt, incorrect feed or gateway error', async () => {
  const source = trigger();
  for (const reply of [
    { structuredContent: { ...batch, receipt: null } },
    { structuredContent: { ...batch, feed: 'other' } },
    { structuredContent: { ...batch, folder: 'other' } },
    { structuredContent: { ...batch, messages: [{ref: {...batch.messages[0].ref,account:'elsewhere@example.org'}}] } },
    { isError: true, content: [{ type: 'text', text: 'Access denied' }] },
  ]) {
    const ctx = pollContext(reply);
    await assert.rejects(source.poll.call(ctx));
    assert.equal(ctx.calls.length, 3);
  }
});
