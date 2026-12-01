import {useCallback,useEffect,useState} from 'react'
import {ShieldCheck} from 'lucide-react'

type Renewal = {
  enabled:boolean; worker_running:boolean; state:string; message:string;
  last_check_utc?:string|null; next_check_utc?:string|null;
  last_renewal_utc?:string|null; expires_at_utc?:string|null;
  seconds_remaining?:number|null; wake_warning?:string;
  last_attempt_utc?:string|null; last_attempt_state?:string; last_attempt_http_status?:number|null;
  last_attempt_provider_code?:string|null
}

const endpoint='/api/dhan/session-renewal'
const stamp=(value?:string|null)=>value
  ? new Date(value).toLocaleString('en-IN',{timeZone:'Asia/Kolkata',hour12:false})+' IST'
  : 'Not yet available'

async function request(enabled?:boolean):Promise<Renewal>{
  const response=await fetch(endpoint,enabled===undefined?{cache:'no-store'}:{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({enabled,confirm_renewal:enabled})
  })
  if(!response.ok)throw new Error('Could not update or read the local renewal service.')
  return await response.json() as Renewal
}

export default function DhanRenewalPanel({variant='cockpit'}:{variant?:'cockpit'|'data'|'settings'}){
  const [state,setState]=useState<Renewal|null>(null)
  const [busy,setBusy]=useState(false)
  const [error,setError]=useState('')
  const refresh=useCallback(async()=>{
    try{setState(await request());setError('')}
    catch{setError('Automatic renewal status is unavailable. Check the local API.')}
  },[])
  useEffect(()=>{
    void refresh()
    const timer=window.setInterval(()=>void refresh(),30000)
    return()=>window.clearInterval(timer)
  },[refresh])
  const configure=async(enabled:boolean)=>{
    if(enabled&&!window.confirm('Allow QuantLab to renew your active Dhan Web token automatically? Renewal replaces the old token and may interrupt other apps using it.'))return
    setBusy(true);setError('')
    try{setState(await request(enabled))}
    catch{setError('Could not save renewal consent. Check the local API and retry.')}
    finally{setBusy(false)}
  }
  return <section className={variant==='settings'?'ql-dhan-renewal':variant==='data'?'mdw-connect-form':'tc-token-form'} aria-label="Automatic Dhan token renewal">
    <strong><ShieldCheck size={15}/> Automatic token renewal</strong>
    <p className={variant==='settings'?undefined:variant==='data'?'mdw-footnote':'tc-muted'}>Enable once to renew an active Dhan Web token before it expires. The replacement stays in your private local configuration. No PIN or TOTP secret is stored.</p>
    <p role="status">{state?(state.enabled?'Enabled':'Disabled')+' · '+(state.worker_running?'Worker running':'Worker offline'):'Checking local service…'}</p>
    {state&&<><p>{state.message}</p>
      {state.expires_at_utc&&<small>Expires: {stamp(state.expires_at_utc)}</small>}
      {state.enabled&&state.next_check_utc&&<small>Next check: {stamp(state.next_check_utc)}</small>}
      {state.last_renewal_utc&&<small>Last replacement saved: {stamp(state.last_renewal_utc)}</small>}
      {state.last_attempt_utc&&<small>Last rotation outcome: {state.last_attempt_state?.replaceAll('_',' ')} · {stamp(state.last_attempt_utc)}
        {state.last_attempt_http_status?' · HTTP '+state.last_attempt_http_status:''}
        {state.last_attempt_provider_code?' ('+state.last_attempt_provider_code+')':''}</small>}
      {state.state==='renewed_memory_only'&&<p role="alert">A replacement token is in memory only. Do not restart; the worker will retry private storage.</p>}
      {state.enabled&&state.state==='reauthorization_required'&&<p role="alert">Automatic renewal cannot recover a rejected token. Reconnect once in local Connections.</p>}
      {state.wake_warning&&<p role="alert">{state.wake_warning}</p>}
    </>}
    {error&&<p role="alert">{error}</p>}
    <button type="button" className={variant==='settings'?'ws-button primary':variant==='data'?'mdw-button secondary':undefined}
      disabled={!state||busy} onClick={()=>void configure(!state?.enabled)}>
      {busy?'Saving…':state?.enabled?'Disable automatic renewal':'Enable automatic renewal'}
    </button>
    <small>Keep QuantLab running and the computer awake. If the token expires while offline or Dhan refuses renewal, reconnect once with a fresh Dhan Web token.</small>
  </section>
}
