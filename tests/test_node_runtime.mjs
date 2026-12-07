import test from 'node:test'
import assert from 'node:assert/strict'
import {mkdtempSync, mkdirSync, symlinkSync, writeFileSync, readFileSync, rmSync} from 'node:fs'
import {tmpdir} from 'node:os'
import {join, resolve} from 'node:path'
import {spawnSync} from 'node:child_process'
import {compatibleRuntime} from '../scripts/node_runtime_compat.mjs'

const root=resolve(import.meta.dirname,'..')

test('npm 12.2 rejects Node 22.22.1, accepts a sufficiently patched Node',()=>{
  assert.equal(compatibleRuntime('v22.22.1','12.2.0'),false)
  assert.equal(compatibleRuntime('v22.22.2','12.2.0'),true)
  assert.equal(compatibleRuntime('v22.23.5','12.2.0'),true)
  assert.equal(compatibleRuntime('v24.14.9','12.2.0'),false)
  assert.equal(compatibleRuntime('v24.15.0','12.2.0'),true)
  assert.equal(compatibleRuntime('v26.0.0','12.2.0'),true)
  assert.equal(compatibleRuntime('v20.19.0','12.2.0'),false)
})

test('bundled npm 10 and current supported Node 22 releases work',()=>{
  assert.equal(compatibleRuntime('v22.23.5','10.9.9'),true)
  assert.equal(compatibleRuntime('v22.16.0','10.9.2'),true)
  assert.equal(compatibleRuntime('v22.12.0','11.3.0'),true)
  assert.equal(compatibleRuntime('v24.22.3','11.5.0'),true)
  assert.equal(compatibleRuntime('v22.23.5','13.0.0'),false)
  assert.equal(compatibleRuntime('broken','10.9.9'),false)
  assert.equal(compatibleRuntime('v22.22.1','broken'),false)
})

test('npm 12 only grants esbuild installation script, not every dependency',()=>{
  const pkg=JSON.parse(readFileSync(join(root,'package.json'),'utf8'))
  assert.deepEqual(pkg.allowScripts,{esbuild:true})
  assert.ok(!pkg.scripts.build.includes('dangerously'))
})

test('setup and launcher both source the shared selector (child PATH cannot propagate)',()=>{
  const setup=readFileSync(join(root,'scripts/start.sh'),'utf8')
  const launcher=readFileSync(join(root,'scripts/run_workstation.sh'),'utf8')
  assert.match(setup,/source "\$ROOT\/scripts\/node_runtime\.sh"/)
  assert.match(setup,/quantlab_activate_node_runtime "\$ROOT"/)
  assert.match(launcher,/quantlab_activate_node_runtime "\$ROOT" offline/)
  assert.match(setup,/\$\(npm --version\)/)
  assert.match(setup,/require\('esbuild'\)/)
})

test('offline launcher selects local Node/npm if global pair is incompatible',()=>{
  const temp=mkdtempSync(join(tmpdir(),'quantlab-node-bootstrap-'))
  try{
    symlinkSync(join(root,'scripts'),join(temp,'scripts'),'dir')
    const globalbin=join(temp,'broken-global-bin')
    const arch=process.arch==='arm64'?'arm64':'x64'
    const portable=join(temp,'.local-tools',`node-v22.23.5-linux-${arch}`,'bin')
    for(const dir of [globalbin,portable])mkdirSync(dir,{recursive:true})
    const fakeNode=(value)=>`#!/usr/bin/env bash
if [ "\${1:-}" = "--version" ]; then echo ${value}; else exec "${process.execPath}" "$@"; fi
`
    const fakeNpm=(value)=>`#!/usr/bin/env bash
if [ "\${1:-}" = "--version" ]; then echo ${value}; else exit 2; fi
`
    writeFileSync(join(globalbin,'node'),fakeNode('v22.22.1'),{mode:0o755})
    writeFileSync(join(globalbin,'npm'),fakeNpm('12.2.0'),{mode:0o755})
    writeFileSync(join(portable,'node'),fakeNode('v22.23.5'),{mode:0o755})
    writeFileSync(join(portable,'npm'),fakeNpm('10.9.9'),{mode:0o755})
    const command='source "$1/scripts/node_runtime.sh"; quantlab_activate_node_runtime "$1" offline || exit 7; printf "%s|%s|%s\\n" "$QUANTLAB_NODE_RUNTIME_CHOICE" "$(node --version)" "$(npm --version)"'
    const result=spawnSync('bash',['-c',command,'bash',temp],{
      encoding:'utf8',env:{...process.env,PATH:globalbin+':'+process.env.PATH}
    })
    assert.equal(result.status,0,result.stderr)
    assert.equal(result.stdout.trim(),'portable|v22.23.5|10.9.9')
  }finally{rmSync(temp,{recursive:true,force:true})}
})

test('compatible system pair is left unchanged',()=>{
  const temp=mkdtempSync(join(tmpdir(),'quantlab-node-compatible-'))
  try{
    symlinkSync(join(root,'scripts'),join(temp,'scripts'),'dir')
    const bin=join(temp,'bin')
    mkdirSync(bin,{recursive:true})
    writeFileSync(join(bin,'node'),`#!/usr/bin/env bash
if [ "\${1:-}" = "--version" ]; then echo v22.23.5; else exec "${process.execPath}" "$@"; fi
`,{mode:0o755})
    writeFileSync(join(bin,'npm'),'#!/usr/bin/env bash\necho 10.9.9\n',{mode:0o755})
    const cmd='source "$1/scripts/node_runtime.sh"; quantlab_activate_node_runtime "$1" offline || exit 7; printf "%s\\n" "$QUANTLAB_NODE_RUNTIME_CHOICE"'
    const result=spawnSync('bash',['-c',cmd,'bash',temp],{
      encoding:'utf8',env:{...process.env,PATH:bin+':'+process.env.PATH}
    })
    assert.equal(result.status,0,result.stderr)
    assert.equal(result.stdout.trim(),'system')
  }finally{rmSync(temp,{recursive:true,force:true})}
})


test('workstation opens Vite before API readiness and supervises both workers',()=>{
  const launcher=readFileSync(join(root,'scripts/run_workstation.sh'),'utf8')
  const syntax=spawnSync('bash',['-n',join(root,'scripts/run_workstation.sh')],{encoding:'utf8'})
  assert.equal(syntax.status,0,syntax.stderr)
  assert.match(launcher,/QUANTLAB_API_READY_TIMEOUT_SECONDS:-120/)
  assert.match(launcher,/API_READY_DEADLINE/)
  assert.match(launcher,/while :; do/)
  assert.match(launcher,/curl --fail --silent --max-time 3/)
  assert.match(launcher,/kill -0 "\$API_PID"/)
  assert.doesNotMatch(launcher,/seq 1 40/)
  assert.match(launcher,/Python API healthy; browser connects automatically/)
  assert.match(launcher,/bash scripts\/start.sh prepare/)
  assert.ok(launcher.indexOf("UI_PID=$!")<launcher.indexOf("API_PID=$!"))
  assert.ok(launcher.indexOf("UI_PID=$!")<launcher.indexOf("API_READY_DEADLINE="))
  assert.match(launcher,/wait -n "\$UI_PID" "\$API_PID"/)
  assert.match(readFileSync(join(root,"src/main.tsx"),"utf8"),/fetch\(\x27\/api\/ready\x27/)
})


import {alignIndicator} from '../src/indicatorAlignment.mjs'
test('live indicators require exact source, timestamps, values, expiry and latest receipt',()=>{
  const rows=[['a',10],['b',20],['c',30]]
  const item={id:'i',name:'Example',revision:2,last_utc:'c',alignment:{source:'chain_spot_receipts',expiry:'expiry',rows:rows.slice(1)},plot:{x:['b','c'],traces:[{name:'v',y:[1,2]}]}}
  assert.deepEqual(alignIndicator(item,'chain_spot_receipts','expiry',rows,['a','b','c']),[{name:'Example v2 · v',y:[null,1,2]}])
  assert.equal(alignIndicator(item,'chain_spot_receipts','other',rows,['b','c']),null)
  assert.equal(alignIndicator(item,'index_minutes',null,rows,['b','c']),null)
  assert.equal(alignIndicator(item,'chain_spot_receipts','expiry',[['b',21],['c',30]],['b','c']),null)
  assert.equal(alignIndicator(item,'chain_spot_receipts','expiry',[...rows,['d',40]],['b','c','d']),null)
  assert.equal(alignIndicator(item,'chain_spot_receipts','expiry',rows,['unknown']),null)
})


test('every supported launcher alias opens only the current React/FastAPI workstation',()=>{
  const temp=mkdtempSync(join(tmpdir(),'quantlab-launcher-only-'))
  try{
    mkdirSync(join(temp,'scripts'))
    for(const name of ['run.sh','scripts/start.sh']){
      writeFileSync(join(temp,name),readFileSync(join(root,name)),{mode:0o755})
    }
    writeFileSync(join(temp,'scripts/run_workstation.sh'),'#!/usr/bin/env bash\nprintf "CURRENT_WORKSTATION\\n"\n',{mode:0o755})
    for(const launcher of ['run.sh','scripts/start.sh']){
      for(const args of [[],['workstation'],['research'],['web'],['both']]){
        const result=spawnSync('bash',[join(temp,launcher),...args],{encoding:'utf8'})
        assert.equal(result.status,0,result.stderr)
        assert.equal(result.stdout.trim(),'CURRENT_WORKSTATION')
      }
      const retired=spawnSync('bash',[join(temp,launcher),'legacy-streamlit'],{encoding:'utf8'})
      assert.equal(retired.status,2)
      assert.doesNotMatch(retired.stdout,/CURRENT_WORKSTATION/)
      const syntax=spawnSync('bash',['-n',join(root,launcher)],{encoding:'utf8'})
      assert.equal(syntax.status,0,syntax.stderr)
    }
    assert.doesNotMatch(readFileSync(join(root,'requirements.txt'),'utf8'),/^streamlit\b/im)
    assert.doesNotMatch(readFileSync(join(root,'scripts/start.sh'),'utf8'),/8501|streamlit/i)
  }finally{rmSync(temp,{recursive:true,force:true})}
})


test('Indian market dates ignore the browser host timezone, including midnight and leap days',()=>{
  const script=`
    import assert from 'node:assert/strict';
    import {indiaDate,indiaYearsAgo,shiftIndiaDay,indiaStoredDay,indiaStamp} from './src/indiaMarketClock.ts';
    const before=Date.parse('2026-11-29T18:29:59Z');
    const after=Date.parse('2026-11-29T18:30:00Z');
    assert.equal(indiaDate(before),'2026-11-29');
    assert.equal(indiaDate(after),'2026-11-30');
    assert.equal(indiaStoredDay('2026-11-29T18:30:00+00:00'),'2026-11-30');
    assert.equal(indiaStoredDay('2026-11-29'),'2026-11-29');
    assert.equal(indiaStoredDay('2026-11-29T23:30:00'),'2026-11-29');
    assert.equal(shiftIndiaDay(indiaDate(after),-1),'2026-11-29');
    assert.equal(indiaYearsAgo(1,Date.parse('2024-02-29T07:00:00Z')),'2023-02-28');
    assert.match(indiaStamp('2026-11-29T18:30:00Z'),/IST$/);
  `;
  for(const tz of ['America/Los_Angeles','UTC','Asia/Kolkata']){
    const result=spawnSync(process.execPath,['--experimental-strip-types','--input-type=module','-e',script],{cwd:root,env:{...process.env,TZ:tz},encoding:'utf8'});
    assert.equal(result.status,0,tz+': '+result.stderr);
  }
})


test('workstation Vite configuration never watches runtime data or .env',async()=>{
  const {resolveConfig}=await import('vite')
  const config=await resolveConfig({root,configFile:join(root,'vite.config.ts')},'serve')
  assert.equal(config.server.watch,null)
  assert.equal(config.server.hmr,false)
  assert.equal(config.server.proxy['/api'].target,'http://127.0.0.1:8765')
})
