import { NodeConnectionTypes, NodeOperationError } from 'n8n-workflow';
import type { INodeExecutionData, INodeType, INodeTypeDescription, IPollFunctions } from 'n8n-workflow';
import { callGateway } from './YaMa.node';

export class YaMaTrigger implements INodeType {
  description: INodeTypeDescription = {
    displayName: 'Yandex Mail Trigger (Ya-Ma)',
    name: 'yaMaTrigger',
    icon: 'file:ya-ma.png',
    group: ['trigger'],
    version: 1,
    polling: true,
    description: 'Deliver a batch of messages until Acknowledge Batch confirms processing',
    defaults: { name: 'Yandex Mail Trigger' },
    inputs: [],
    outputs: [NodeConnectionTypes.Main],
    credentials: [{ name: 'yaMaApi', required: true }],
    properties: [
      {
        displayName: 'Account', name: 'account', type: 'string', default: '', required: true,
        placeholder: 'orders@example.org', description: 'Full connected Yandex Mail address',
      },
      {
        displayName: 'Folder', name: 'folder', type: 'string', default: 'INBOX', required: true,
      },
      {
        displayName: 'Feed', name: 'feed', type: 'string', default: '', required: true,
        description: 'Stable name specific to this workflow. Reuse it on retries.',
      },
      {
        displayName: 'Limit', name: 'limit', type: 'number', default: 25,
        typeOptions: { minValue: 1, maxValue: 100 },
      },
      {
        displayName: 'Include Existing', name: 'include_existing', type: 'boolean', default: false,
        description: 'Whether to include older mail when this feed is first registered',
      },
      {
        displayName: 'After processing the whole batch, call Acknowledge Batch with account, folder, feed and receipt. Until then the batch may be delivered again.',
        name: 'ackNotice', type: 'notice', default: '',
      },
    ],
  };

  async poll(this: IPollFunctions): Promise<INodeExecutionData[][] | null> {
    try {
      const account = (this.getNodeParameter('account') as string).trim().toLowerCase();
      const folder = this.getNodeParameter('folder') as string;
      const feed = this.getNodeParameter('feed') as string;
      const limit = this.getNodeParameter('limit') as number;
      const include_existing = this.getNodeParameter('include_existing') as boolean;
      if (!account || !folder.trim() || !feed.trim() || !Number.isInteger(limit) ||
          limit < 1 || limit > 100 || typeof include_existing !== 'boolean')
        throw new Error('Check the account, folder, feed and batch settings');
      // The gateway owns the cursor. One item represents one acknowledgement,
      // including a pending receipt whose messages were removed between polls.
      const batch = await callGateway.call(this, 'poll_new', { account, folder, feed, limit, include_existing });
      if (!batch || !Array.isArray(batch.messages) || batch.feed !== feed || batch.folder !== folder ||
          (batch.account !== undefined && batch.account !== account))
        throw new Error('Invalid Yandex Mail batch or mismatched feed');
      if (batch.messages.some((m: { ref?: { account?: string; folder?: string } }) =>
          m?.ref?.account !== account || m?.ref?.folder !== folder))
        throw new Error('Message reference is outside the selected mailbox or folder');
      if (batch.receipt === null && batch.messages.length === 0) return null;
      if (typeof batch.receipt !== 'string' || !batch.receipt.trim())
        throw new Error('Yandex Mail batch requires a receipt');
      return [[{ json: { ...batch, account } }]];
    } catch (error) {
      throw new NodeOperationError(this.getNode(), error instanceof Error ? error : 'Yandex Mail polling failed');
    }
  }
}
