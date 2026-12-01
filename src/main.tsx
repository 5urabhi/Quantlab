import React,{Suspense,useEffect,useState} from 'react'
import ReactDOM from 'react-dom/client'

// V2 is the default. The exact old React workbench remains available during
// migration at ?ui=classic, enabling live-feature regression testing/rollback.
const App = React.lazy(()=>import('./Workstation'))
const ClassicApp = React.lazy(()=>import('./WorkstationClassic'))
const Selected = new URLSearchParams(window.location.search).get('ui')==='classic'
  ?ClassicApp:App

// The browser can load while Uvicorn is still reconciling saved sources.
 // Do not mount panels that would cache failed requests or stale readiness.
function EngineGate(){
  const [ready,setReady]=useState(false)
  const [slow,setSlow]=useState(false)
  useEffect(()=>{
    let stopped=false
    let retry:ReturnType<typeof setTimeout>|undefined
    let active:AbortController|undefined
    const began=Date.now()
    async function probe(){
      active=new AbortController()
      const abort=setTimeout(()=>active?.abort(),3000)
      try{
        const response=await fetch('/api/ready',{signal:active.signal,cache:'no-store'})
        if(response.ok){
          const result=await response.json()
          if(result.ok===true&&result.mode==='local'&&result.broker_orders_enabled===false){
            if(!stopped)setReady(true)
            return
          }
        }
      }catch{/* API is still starting or temporarily unavailable. */}
      finally{clearTimeout(abort)}
      if(!stopped){
        setSlow(Date.now()-began>=30000)
        retry=setTimeout(probe,1500)
      }
    }
    void probe()
    return ()=>{stopped=true;clearTimeout(retry);active?.abort()}
  },[])
  if(ready)return <Selected/>
  return <main style={{minHeight:'100vh',boxSizing:'border-box',background:'#101114',
    color:'#f2f3f5',display:'grid',placeItems:'center',fontFamily:'system-ui,sans-serif',padding:24}}>
    <section role="status" aria-live="polite" style={{width:'min(480px,100%)',padding:28,
      background:'#191b20',border:'1px solid #34363c',borderRadius:12}}>
      <div style={{fontSize:12,letterSpacing:3,color:'#f4c64b'}}>QUANTLAB</div>
      <h1 style={{fontSize:24,margin:'16px 0 8px'}}>Starting local engine</h1>
      <progress aria-label="Engine initialization" style={{width:'100%',accentColor:'#f4c64b'}}/>
      <p style={{lineHeight:1.6,color:'#bec3ce'}}>The browser is open. Python is initializing the saved market library in parallel. The workspace will connect automatically.</p>
      {slow&&<p style={{color:'#f4c64b'}}>Large libraries can take longer. Check the launch terminal if the engine does not connect.</p>}
      <p style={{fontSize:12,color:'#a5acb8'}}>Market data and recording readiness have not yet been verified.</p>
    </section>
  </main>
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <Suspense fallback={<div role="status" style={{padding:24,color:'#b5d6e6'}}>
      Loading local QuantLab workspace…
    </div>}>
      <EngineGate/>
    </Suspense>
  </React.StrictMode>
)
