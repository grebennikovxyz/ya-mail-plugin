const assert = require('node:assert/strict');
const { YaMa } = require('../dist/nodes/YaMa/YaMa.node.js');
const { YaMaTrigger } = require('../dist/nodes/YaMa/YaMaTrigger.node.js');
const node = new YaMa();
const url = process.argv[2];

async function execute(operation, parameters, token) {
  const context = {
    getInputData: () => [{}],
    getNode: () => ({ name: 'Яндекс Почта' }),
    continueOnFail: () => true,
    getNodeParameter: (key) => (key === 'operation' ? operation : parameters[key]),
    getCredentials: async () => ({ url, token }),
    helpers: {
      async httpRequestWithAuthentication(name, options) {
        assert.equal(name, 'yaMaApi');
        const response = await fetch(options.url, {
          method: options.method,
          headers: {
            ...options.headers,
            'Content-Type': 'application/json',
            Authorization: 'Bearer ' + token,
          },
          body: JSON.stringify(options.body),
          redirect: 'error',
        });
        if (!response.ok) throw Object.assign(new Error(), { statusCode: response.status });
        const body = await response.text();
        return body ? JSON.parse(body) : undefined;
      },
    },
  };
  if (operation === 'trigger') return new YaMaTrigger().poll.call(context);
  return (await node.execute.call(context))[0][0].json;
}
(async () => {
  const token = process.env.TEST_YA_MAIL_TOKEN;
  const listed = await execute('list_accounts', {}, token);
  assert.deepEqual(listed.result.accounts, [{ email: 'fixture@example.org', mode: 'read' }]);
  const unknown = await execute(
    'list_folders',
    { list_folders_account: 'absent@example.org' },
    token,
  );
  assert.match(unknown.error, /Подключите этот ящик/);
  const denied = await execute('list_accounts', {}, 'invalid');
  assert.match(denied.error, /HTTP 401/);
  const settings = { account: 'fixture@example.org', folder: 'INBOX', feed: 'orders', limit: 1, include_existing: true };
  const poll = () => execute('trigger', settings, token);
  const batch = await poll();
  assert.equal(batch[0][0].json.messages[0].ref.uid, 1);
  assert.deepEqual(await poll(), batch);
  const ack = await execute('acknowledge_batch', Object.fromEntries(
    ['account', 'folder', 'feed', 'receipt'].map(key => ['acknowledge_batch_' + key, batch[0][0].json[key]]),
  ), token);
  assert.equal(ack.result.advanced, true);
  assert.equal(await poll(), null);
  console.log('n8n HTTPS verified incl. token rejection, trigger redelivery, acknowledgement and idle poll.');
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
