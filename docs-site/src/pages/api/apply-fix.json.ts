import type { APIRoute } from 'astro';
import { localPort } from '../../runtime-settings';

const actions = [
  'codebase-memory.index',
  'docs-site.restart',
  'generated.refresh',
  'project.repair',
  'rag.reindex',
  'project-onboard',
  'quality-profile',
  'verify-patch',
  'skill-audit',
  'runtime.install-start',
  'runtime.start'
];

export const GET: APIRoute = async () =>
  new Response(
    JSON.stringify({
      status: 'ok',
      fix_server: `http://127.0.0.1:${localPort('FIX_PORT', 4322)}`,
      actions
    }),
    {
      headers: {
        'content-type': 'application/json; charset=utf-8',
        'cache-control': 'no-store'
      }
    }
  );
