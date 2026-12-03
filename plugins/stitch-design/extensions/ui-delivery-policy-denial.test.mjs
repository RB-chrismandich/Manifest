import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import test from 'node:test';

import uiDeliveryPolicy from './ui-delivery-policy.ts';
import { execute, extensionApi, fixture, taskWithStitchGrant, withApproval } from './ui-delivery-policy-helpers.test.mjs';

// #956: a blocked Stitch call must name the package, the failed precondition
// and the doc, so an agent can tell the operator what to fix.
const input = { screenId: 'screen-17', projectId: 'project-17', prompt: 'compact header' };
const MUTATION = 'mcp__stitch_generate_screen_from_text';
const TASK_FILE = '.omp/ui-delivery/tasks/task.json';

async function boundSetup() {
  const definition = taskWithStitchGrant(input);
  const { api, tools, handlers } = extensionApi(); uiDeliveryPolicy(api);
  const { repo } = await fixture(definition);
  const status = tools.find((entry) => entry.name === 'ui_delivery_status');
  return { definition, repo, hook: handlers.get('tool_call'), bind: () => execute(status, { taskFile: TASK_FILE }, repo) };
}

test('an unbound Stitch mutation names the package, the missing digest and the doc', async () => {
  const { hook } = await boundSetup();

  const denied = await hook({ toolName: MUTATION, input, toolCallId: 'unbound-1' });

  assert.equal(denied.block, true);
  assert.match(denied.reason, /^stitch-design ui-delivery gate: /);
  assert.match(denied.reason, /not authorized/i);
  assert.ok(denied.reason.includes(MUTATION), denied.reason);
  assert.ok(denied.reason.includes('no approved task is bound'), denied.reason);
  assert.ok(denied.reason.includes('UI_DELIVERY_APPROVED_TASK_SHA256'), denied.reason);
  assert.ok(denied.reason.includes('UI_DELIVERY_ACTIVE_QUALIFICATION_SHA256'), denied.reason);
  assert.ok(denied.reason.includes('ui_delivery_status'), denied.reason);
  assert.ok(denied.reason.includes('docs/OMP_UI_DELIVERY.md'), denied.reason);
  // Reads still need no task; only the message changed.
  assert.equal(await hook({ toolName: 'mcp__stitch_list_projects', input: {}, toolCallId: 'unbound-read-1' }), undefined);
});

test('a stale binding says the approved digest no longer matches', async () => {
  const { definition, hook, bind } = await boundSetup();

  await withApproval(definition, async () => {
    assert.equal((await bind()).details.approved, true);
    process.env.UI_DELIVERY_APPROVED_TASK_SHA256 = `sha256:${'0'.repeat(64)}`;
    const denied = await hook({ toolName: MUTATION, input, toolCallId: 'stale-env-1' });

    assert.equal(denied.block, true);
    assert.match(denied.reason, /^stitch-design ui-delivery gate: Stitch task authorization is stale \(/);
    assert.ok(denied.reason.includes("UI_DELIVERY_APPROVED_TASK_SHA256 does not match the task's authorization digest"), denied.reason);
    assert.ok(denied.reason.includes('docs/OMP_UI_DELIVERY.md'), denied.reason);
    assert.ok(!denied.reason.includes('Invalid UI delivery task'), denied.reason);
  });
});

test('a stale binding says when the task left the approved state', async () => {
  const { definition, repo, hook, bind } = await boundSetup();

  await withApproval(definition, async () => {
    assert.equal((await bind()).details.approved, true);
    await writeFile(join(repo, TASK_FILE), JSON.stringify({ ...definition, state: 'building' }));
    const denied = await hook({ toolName: MUTATION, input, toolCallId: 'stale-state-1' });

    assert.equal(denied.block, true);
    assert.ok(denied.reason.includes('its state is "building"'), denied.reason);
  });
});

test('a policy denial under a live binding still names the package and the doc', async () => {
  const { definition, hook, bind } = await boundSetup();

  await withApproval(definition, async () => {
    assert.equal((await bind()).details.approved, true);
    const denied = await hook({ toolName: 'mcp__stitch_get_project', input: { projectId: 'project-999' }, toolCallId: 'foreign-1' });

    assert.equal(denied.block, true);
    assert.match(denied.reason, /^stitch-design ui-delivery gate: /);
    assert.match(denied.reason, /not authorized/i);
    assert.ok(denied.reason.includes('docs/OMP_UI_DELIVERY.md'), denied.reason);
  });
});
