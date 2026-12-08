import assert from 'node:assert/strict';import {handleMcp} from '../server/mcp.mjs';
const DB={prepare(sql){let values=[];return{bind(...args){values=args;return this;},async first(){if(sql.includes('FROM accounts'))return values[0]==='admin@example.test'?{id:'administrator'}:null;return null;}};}};
async function call(method,params={},email='',id=''){const r=await handleMcp(new Request('https://seven.test/mcp',{method:'POST',headers:{'Content-Type':'application/json',...(email?{'oai-authenticated-user-email':email}:{}),...(id?{'oai-authenticated-user-id':id}:{})},body:JSON.stringify({jsonrpc:'2.0',id:1,method,params})}),{DB,AUTH_PEPPER:'disposable-mcp-test-pepper-1234567890'});return{status:r.status,body:await r.json()};}
let n=0;const eq=(a,b)=>{assert.deepEqual(a,b);n++;};
eq((await call('server/discover')).body.result.supportedVersions[0],'2026-07-28');
eq((await call('tools/list')).body.result.tools.find(t=>t.name==='huntflow_connection_status').annotations.readOnlyHint,true);
eq((await call('tools/list')).body.result.tools.find(t=>t.name==='huntflow_apply_update').annotations.readOnlyHint,false);
eq((await call('tools/call',{name:'huntflow_connection_status'})).status,401);
eq((await call('tools/call',{name:'huntflow_connection_status'},'admin@example.test')).status,401);
eq((await call('tools/call',{name:'huntflow_connection_status'},'recruiter@example.test','u1')).body.result.isError,true);
const ok=await call('tools/call',{name:'huntflow_connection_status'},'admin@example.test','u2');eq(ok.body.result.isError,false);eq(JSON.parse(ok.body.result.content[0].text).connected,false);
eq((await call('tools/call',{name:'delete_everything'},'admin@example.test','u2')).body.result.isError,true);
console.log(n+' cloud tool discovery and admin access checks passed.');
